"""#255: `single_model_mode` is inferred once, at a server's first fingerprint.

The maintainer's rule (ticket comments 6766 as narrowed by 7680): infer on first configuration of the
server, and a manual setting is respected thereafter. Three properties this file exists to hold:

* **one-directional** — inference only ever turns the flag on. A wrong *on* serialises traffic that
  nothing absorbs; a wrong *off* pays a swap window the warm guard (#103) partly covers.
* **fingerprint cycles only** — the first successful probe and a forced refresh. An ordinary health
  cycle must not re-ask, so there is no mid-life write to guard.
* **a human value is final** — every surface where naming the value is a decision stamps
  `single_model_human_set_at`, and inference refuses to run while that marker is set. The stamp
  follows the *change*: an echoed field is not an edit (#243's round-trip precedent).

The verdict itself is a pure function (`proxy/single_model.py`), so its matrix is tested directly;
the integration half runs discovery against fake engines that report residency the way LM Studio,
Ollama and llama.cpp do.
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import pathlib
import socket
import uuid
from contextlib import asynccontextmanager

import pytest
import sqlalchemy as sa
import uvicorn
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Column, Index, Integer, MetaData, String, Table, inspect
from sqlalchemy.engine import make_url
from sqlmodel import SQLModel, select

from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    EDIT_SOURCE_INFERENCE,
    INFERENCE_ACTOR_NAME,
    ConnectMode,
    EngineType,
    Server,
    ServerEdit,
    ShareScope,
    User,
    utcnow,
)
from buncha_ai.notify.manager import NotificationManager
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.proxy.engines import LOADED, LOADING, NOT_LOADED
from buncha_ai.proxy.route_matrix import load_matrix
from buncha_ai.proxy.single_model import single_model_verdict
from buncha_ai_mcp.server import build_server

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59999"
VERSIONS_DIR = os.path.abspath(
    os.path.join(__file__, "..", "..", "packages", "router", "alembic", "versions")
)
REVISION_FILE = "c9e4a2f6d8b3_single_model_inference_provenance.py"


def _uniq(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


# --------------------------------------------------------------------------- the verdict matrix
def test_a_one_model_server_is_excluded_whatever_its_family_reports():
    """The flag is a no-op on a one-model box (#255 step 1): excluded before any family logic.

    The exclusion runs on the advertised count rather than on residency, so the case where LM Studio
    reports a resident model is still excluded — otherwise a one-model LM Studio would get a flag
    turned on for a queueing shape that cannot exist.
    """
    for family in (EngineType.lmstudio.value, EngineType.ollama.value, EngineType.llama_cpp.value):
        verdict = single_model_verdict(family, 1, {"only": LOADED})
        assert verdict.turn_on is False
        assert "no-op" in verdict.evidence and "1 model" in verdict.evidence


def test_lmstudio_one_resident_of_several_is_the_on_verdict():
    """The example the maintainer named (7680): one resident while several are advertised."""
    verdict = single_model_verdict(
        EngineType.lmstudio.value, 3, {"a": LOADED, "b": NOT_LOADED, "c": NOT_LOADED}
    )
    assert verdict.turn_on is True
    assert "one model resident" in verdict.evidence and "3 are advertised" in verdict.evidence


def test_lmstudio_two_resident_is_decisive_against_the_flag():
    verdict = single_model_verdict(
        EngineType.lmstudio.value, 3, {"a": LOADED, "b": LOADED, "c": NOT_LOADED}
    )
    assert verdict.turn_on is False
    assert "2 models resident" in verdict.evidence


def test_lmstudio_that_cannot_answer_is_a_stated_absence():
    """A cycle whose native read failed must not read as "the engine is not exclusive"."""
    verdict = single_model_verdict(EngineType.lmstudio.value, 3, None)
    assert verdict.turn_on is False
    assert "could not answer" in verdict.evidence


def test_lmstudio_with_no_settled_resident_model_infers_nothing():
    # Nothing loaded, or a load still in flight at registration, says nothing about exclusivity:
    # a swap in progress is exactly the state that would make the flag right, and the router cannot
    # tell it from a cold start.
    for states in ({"a": NOT_LOADED, "b": NOT_LOADED}, {"a": LOADING, "b": NOT_LOADED}):
        verdict = single_model_verdict(EngineType.lmstudio.value, 2, states)
        assert verdict.turn_on is False
        assert "no settled resident model" in verdict.evidence


def test_ollama_one_resident_proves_nothing_but_two_resident_is_decisive():
    """Ollama keeps several models resident when memory allows, so one is not exclusivity (6766)."""
    one = single_model_verdict(EngineType.ollama.value, 3, {"a": LOADED, "b": NOT_LOADED})
    assert one.turn_on is False and "proves nothing" in one.evidence
    two = single_model_verdict(EngineType.ollama.value, 3, {"a": LOADED, "b": LOADED})
    assert two.turn_on is False and "holds several" in two.evidence


def test_a_family_default_is_a_prior_never_a_verdict():
    """llama.cpp keeps one model resident by default and publishes no load state (#255).

    The prior is worth showing the operator — it explains why the flag is off on their llama.cpp box
    and what to do about it — but a family default cannot flip anything, because the same family can
    be launched with several models.

    oMLX used to be in this loop. #440 took it out: the claim that it keeps one model resident was
    attributed to `engine_state.py`, which says the opposite of it, and the fleet's only oMLX host
    contradicts it. There is a test for oMLX below, and it is the reason this one names llama.cpp
    rather than a set.
    """
    for family in (EngineType.llama_cpp.value,):
        verdict = single_model_verdict(family, 3, None)
        assert verdict.turn_on is False
        assert "prior rather than an observation" in verdict.evidence
        assert family in verdict.evidence


def test_omlx_holding_several_models_up_can_never_support_the_flag():
    """#440: oMLX is a several-models-resident family, not a one-model-resident prior.

    The grouping was not harmless. `_PRIOR_ONLY` feeds the evidence sentence, and the evidence
    sentence is shown on the server card and in `get_server` (#255), so an oMLX operator was told
    their box is presumed to swap models when it does not. Nothing routes on a prior today, so this
    was not a live behaviour bug — but any future "the family default decides when the engine says
    nothing" rule would have switched an oMLX box into single-model mode and made it serialise
    models it is holding side by side, which is exactly the throughput cost #98's flag exists to
    prevent.

    The evidence for the direction, measured per model change rather than inferred from a family
    name — the 24 h ledger window to 2026-12-09 11:07Z, read from the admin API with no load offered:

    | box | engine | turns served on a model other than the one just served | warm-gate cost of those turns | own prefix still cached |
    |---|---|---|---|---|
    | `box-anon` | oMLX | 332 | p50 **0.00 s** | **323 of 332**, median 20,571 tokens |
    | `box-anon` | LM Studio (`single_model_mode` on) | 17 | p50 **16.15 s** | reports no cache field |

    An exclusive engine unloads the previous model when a second starts, so every one of those 332
    changes would pay a load. This one paid nothing and kept its prefix, which is the answer #440
    asked for in item 1 — and the maintainer's direct report of 2026-11-23 (two or more models
    resident on these hosts) agrees with it.
    """
    no_read = single_model_verdict(EngineType.omlx.value, 3, None)
    assert no_read.turn_on is False
    assert "prior" not in no_read.evidence, (
        "oMLX is back in `_PRIOR_ONLY`: the server card would claim it swaps models")
    assert "proves nothing" in no_read.evidence
    assert EngineType.omlx.value in no_read.evidence

    # And if a future oMLX adapter does answer the residency question, two up is as decisive
    # against the flag as it is on Ollama.
    two_up = single_model_verdict(EngineType.omlx.value, 3, {"a": LOADED, "b": LOADED})
    assert two_up.turn_on is False
    assert "holds several" in two_up.evidence


def test_a_family_is_grouped_exactly_once():
    """The two groupings are disjoint, and each family's reason travels with it (#440).

    `_MULTI_RESIDENT` is a mapping rather than a set because the sentence is per-family: it lands on
    the operator's server card, and a reason copied from a different engine is a reason the card does
    not have. What must not happen either way is a family appearing in both — one grouping says a
    resident model proves nothing, the other says the family default is a prior — since which branch
    answers is then whichever test ran last, and `single_model_verdict` reads them in order.
    """
    from buncha_ai.proxy import single_model as sm

    assert not (set(sm._MULTI_RESIDENT) & sm._PRIOR_ONLY)
    assert EngineType.omlx.value in sm._MULTI_RESIDENT
    assert EngineType.omlx.value not in sm._PRIOR_ONLY
    assert sm._MULTI_RESIDENT[EngineType.omlx.value] in single_model_verdict(
        EngineType.omlx.value, 3, None).evidence, "the family's own reason must reach the card"


def test_families_that_publish_nothing_are_named_in_the_evidence():
    for family in (EngineType.vllm.value, EngineType.openai.value, None):
        verdict = single_model_verdict(family, 4, None)
        assert verdict.turn_on is False
        assert (family or "unknown") in verdict.evidence


def test_every_verdict_cites_the_ticket_that_made_it():
    """A sentence on a card has to be traceable to a rule, not to an unexplained behaviour (#255)."""
    cases = [
        single_model_verdict(EngineType.lmstudio.value, 1, {}),
        single_model_verdict(EngineType.lmstudio.value, 3, {"a": LOADED}),
        single_model_verdict(EngineType.ollama.value, 3, {"a": LOADED}),
        single_model_verdict(EngineType.llama_cpp.value, 3, None),
        single_model_verdict(EngineType.vllm.value, 3, None),
    ]
    assert all("#255" in c.evidence for c in cases), [c.evidence for c in cases]


# --------------------------------------------------------------------------- fake engines
def _lmstudio_app(states: dict[str, str], advertised: list[str]) -> FastAPI:
    app_ = FastAPI()

    @app_.get("/v1/models")
    async def models():
        return {"object": "list", "data": [
            {"id": mid, "object": "model", "owned_by": "lmstudio"} for mid in advertised
        ]}

    @app_.get("/api/v0/models")
    async def native():
        return {"object": "list", "data": [
            {"id": mid, "type": "llm", "max_context_length": 4096, "state": states.get(mid, "not-loaded")}
            for mid in advertised
        ]}

    return app_


def _ollama_app(states: dict[str, str], advertised: list[str]) -> FastAPI:
    app_ = FastAPI()

    @app_.get("/v1/models")
    async def models():
        return {"object": "list", "data": [
            {"id": mid, "object": "model", "owned_by": "ollama"} for mid in advertised
        ]}

    @app_.get("/api/version")
    async def version():
        return {"version": "0.5.4"}

    @app_.get("/api/tags")
    async def tags():
        return {"models": [{"name": mid} for mid in advertised]}

    @app_.get("/api/ps")
    async def ps():
        return {"models": [
            {"model": mid} for mid, state in states.items() if state == "loaded"
        ]}

    @app_.post("/api/show")
    async def show():
        return {"model_info": {"llama.context_length": 4096}}

    return app_


def _llamacpp_app(advertised: list[str]) -> FastAPI:
    app_ = FastAPI()

    @app_.get("/v1/models")
    async def models():
        return {"object": "list", "data": [
            {"id": mid, "object": "model", "owned_by": "llama.cpp"} for mid in advertised
        ]}

    @app_.get("/props")
    async def props():
        return {"general": {"version": "b2000", "n_ctx": 4096}}

    return app_


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def _start(engine_app: FastAPI, port: int):
    config = uvicorn.Config(engine_app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            return server, task
        await asyncio.sleep(0.05)
    raise RuntimeError(f"engine on port {port} failed to start")


async def _shutdown(server, task) -> None:
    server.should_exit = True
    try:
        await asyncio.wait_for(task, timeout=5)
    except (TimeoutError, asyncio.CancelledError, Exception):
        pass


async def _owner_id() -> int:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    async with get_session_factory()() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        if admin is not None and admin.id is not None:
            return admin.id
        user = User(username=f"smi-{uuid.uuid4().hex[:8]}", password_hash="x", is_admin=True)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user.id


@asynccontextmanager
async def _engine(engine_app: FastAPI, *, human_set: bool = False, single_model: bool = False):
    """Serve ``engine_app`` and yield a direct server row pointing at it.

    The row is planted in the database rather than created through the admin API, so the first
    ``discover_server`` call below is the fingerprint cycle that decides the flag. ``human_set`` is
    the stamp an owner's edit leaves behind — the state inference must refuse to touch.
    """
    port = _free_port()
    server, task = await _start(engine_app, port)
    try:
        owner = await _owner_id()
        async with get_session_factory()() as session:
            srv = Server(
                owner_id=owner, name=_uniq("smi"), connect_mode=ConnectMode.direct,
                engine_url=f"http://127.0.0.1:{port}", share_scope=ShareScope.owner,
                single_model_mode=single_model,
                single_model_human_set_at=utcnow() if human_set else None,
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            sid = srv.id
        assert sid is not None
        yield sid
    finally:
        await _shutdown(server, task)


async def _server_row(sid: int) -> Server:
    async with get_session_factory()() as session:
        row = await session.get(Server, sid)
        assert row is not None
        return row


async def _edit_rows(sid: int) -> list[ServerEdit]:
    async with get_session_factory()() as session:
        return list((await session.exec(
            select(ServerEdit).where(ServerEdit.server_id == sid).order_by(ServerEdit.id)
        )).all())


# --------------------------------------------------------------------------- discovery integration
def test_lmstudio_first_fingerprint_turns_the_flag_on_and_says_why():
    async def _go() -> None:
        app_ = _lmstudio_app(
            {"hot": "loaded", "cold": "not-loaded", "cold2": "not-loaded"},
            ["hot", "cold", "cold2"],
        )
        async with _engine(app_) as sid:
            assert await discover_server(sid)
            srv = await _server_row(sid)
            assert srv.engine_type == EngineType.lmstudio.value
            assert srv.single_model_mode is True, "one resident of three advertised is the verdict"
            assert srv.single_model_inferred_at is not None
            assert "one model resident" in (srv.single_model_evidence or "")

            rows = await _edit_rows(sid)
            assert len(rows) == 1, "an inferred write is attributable, or it looks like a bug"
            assert rows[0].actor_id is None, "no human backs this row"
            assert rows[0].actor_name == INFERENCE_ACTOR_NAME
            assert rows[0].source == EDIT_SOURCE_INFERENCE
            assert "turned single-model mode on" in rows[0].changes_json

    asyncio.run(_go())


def test_an_ordinary_health_cycle_never_re_runs_the_inference():
    """7680: inference runs on fingerprint cycles only — an ordinary cycle must not re-ask (#255).

    The engine is made to report two models resident on the next cycle. If inference ran there it
    would record a new verdict, and the contradiction sentence would appear on a card for a cycle
    that never fingerprinted anything.
    """
    async def _go() -> None:
        states = {"hot": "loaded", "cold": "not-loaded"}
        app_ = _lmstudio_app(states, ["hot", "cold"])
        async with _engine(app_) as sid:
            assert await discover_server(sid)
            first = await _server_row(sid)
            assert first.single_model_mode is True
            stamp = first.single_model_inferred_at
            assert stamp is not None

            states["cold"] = "loaded"  # the operator loads a second model
            assert await discover_server(sid)  # ordinary cycle: the family is cached
            again = await _server_row(sid)
            assert again.single_model_inferred_at == stamp, "an ordinary cycle re-ran inference"
            assert again.single_model_evidence == first.single_model_evidence
            assert len(await _edit_rows(sid)) == 1

    asyncio.run(_go())


def test_a_forced_refresh_re_asks_and_records_the_contradiction_without_turning_the_flag_off():
    """One-directional (6766): a later verdict cannot lower a flag inference turned on, and the
    evidence says the disagreement out loud rather than storing "stays off" beside a flag that is on.
    """
    async def _go() -> None:
        states = {"hot": "loaded", "cold": "not-loaded"}
        app_ = _lmstudio_app(states, ["hot", "cold"])
        async with _engine(app_) as sid:
            assert await discover_server(sid)
            assert (await _server_row(sid)).single_model_mode is True

            states["cold"] = "loaded"
            assert await discover_server(sid, force_reprobe=True)
            srv = await _server_row(sid)
            assert srv.single_model_mode is True, "inference never turns the flag off"
            assert "already on from an earlier verdict" in (srv.single_model_evidence or "")
            assert len(await _edit_rows(sid)) == 1, "no second audit row for a no-op verdict"

    asyncio.run(_go())


def test_a_human_stamped_flag_is_never_touched_by_the_first_fingerprint():
    """7680's added rule: manual setting is respected thereafter — including when the evidence
    would have turned it on. Nothing is recorded either, so the card does not claim a verdict
    the router never made.
    """
    async def _go() -> None:
        app_ = _lmstudio_app({"hot": "loaded", "cold": "not-loaded"}, ["hot", "cold"])
        async with _engine(app_, human_set=True) as sid:
            assert await discover_server(sid)
            srv = await _server_row(sid)
            assert srv.engine_type == EngineType.lmstudio.value, "the family is still detected"
            assert srv.single_model_mode is False, "inference overwrote a human's value"
            assert srv.single_model_inferred_at is None
            assert srv.single_model_evidence is None
            assert await _edit_rows(sid) == []

    asyncio.run(_go())


def test_an_inferred_on_flag_survives_a_human_lowering_it_and_a_later_refresh():
    """Lowering an inferred flag is ordinary editing: it stamps the field, and no later
    fingerprint re-inflates it.
    """
    async def _go() -> None:
        app_ = _lmstudio_app({"hot": "loaded", "cold": "not-loaded"}, ["hot", "cold"])
        async with _engine(app_) as sid:
            assert await discover_server(sid)
            async with get_session_factory()() as session:
                srv = await session.get(Server, sid)
                assert srv is not None
                srv.single_model_mode = False
                srv.single_model_human_set_at = utcnow()  # what the PATCH path stamps
                session.add(srv)
                await session.commit()

            assert await discover_server(sid, force_reprobe=True)
            assert (await _server_row(sid)).single_model_mode is False

    asyncio.run(_go())


def test_ollama_first_fingerprint_records_a_verdict_without_turning_the_flag_on():
    """The verdict is recorded even when nothing turns on (#255): the card says what the router
    saw, so "off" is an answer rather than silence.
    """
    async def _go() -> None:
        app_ = _ollama_app({"a": "loaded", "b": "not-loaded"}, ["a", "b"])
        async with _engine(app_) as sid:
            assert await discover_server(sid)
            srv = await _server_row(sid)
            assert srv.engine_type == EngineType.ollama.value
            assert srv.single_model_mode is False
            assert "proves nothing" in (srv.single_model_evidence or "")
            assert await _edit_rows(sid) == [], "no audit row for a verdict that changed nothing"

    asyncio.run(_go())


def test_llamacpp_records_its_prior_and_leaves_the_flag_to_the_operator():
    async def _go() -> None:
        app_ = _llamacpp_app(["m1", "m2"])
        async with _engine(app_) as sid:
            assert await discover_server(sid)
            srv = await _server_row(sid)
            assert srv.engine_type == EngineType.llama_cpp.value
            assert srv.single_model_mode is False
            assert "prior rather than an observation" in (srv.single_model_evidence or "")

    asyncio.run(_go())


def test_inference_emits_no_notification():
    """#243's event announces an administrator acting. Inference is nobody acting, so an owner
    must not get a "somebody edited your server" notice for a verdict the engine produced.
    """
    captured: list = []

    class Capture:
        name = "capture"
        enabled = True

        async def send(self, event) -> None:
            captured.append(event)

        async def available(self) -> bool:
            return True

    bus = NotificationManager()
    bus.register(Capture())

    async def _go() -> None:
        app_ = _lmstudio_app({"hot": "loaded", "cold": "not-loaded"}, ["hot", "cold"])
        async with _engine(app_) as sid:
            assert await discover_server(sid)
            assert (await _server_row(sid)).single_model_mode is True
            await bus.drain()

    import buncha_ai.notify.manager as manager_module

    original = manager_module._MANAGER
    manager_module._MANAGER = bus
    try:
        asyncio.run(_go())
    finally:
        manager_module._MANAGER = original
    assert [e.event_name for e in captured] == [] or all(
        e.event_name != "server_edited_by_admin" for e in captured
    ), [e.event_name for e in captured]


# --------------------------------------------------------------------------- who owns the value
def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _csrf(client: TestClient, path: str = "/servers") -> str:
    client.get(path)
    return client.cookies.get("lr_csrf")


def _stamp_of(name: str) -> tuple[bool, object]:
    async def _go() -> tuple[bool, object]:
        async with get_session_factory()() as session:
            srv = (await session.exec(select(Server).where(Server.name == name))).first()
            assert srv is not None
            return srv.single_model_human_set_at is not None, srv.single_model_mode

    return asyncio.run(_go())


def test_rest_create_names_the_field_either_way_and_omitting_it_does_not():
    named_true, _ = None, None
    with TestClient(app) as c:
        _login(c)
        omitted = _uniq("smi-omit")
        r = c.post("/admin/api/v1/servers", json={
            "name": omitted, "connect_mode": "tunnel", "engine_url": DEAD_ENGINE,
        })
        assert r.status_code == 201
        assert r.json()["single_model_inferred"] is False, "nothing has run yet"
        named_true = _stamp_of(omitted)[0]

        explicit_false = _uniq("smi-false")
        r = c.post("/admin/api/v1/servers", json={
            "name": explicit_false, "connect_mode": "tunnel", "engine_url": DEAD_ENGINE,
            "single_model_mode": False,
        })
        assert r.status_code == 201
        assert _stamp_of(explicit_false)[0] is True, "naming False is still a human decision"

    assert named_true is False, "an omitted flag must leave the field open for inference"


def test_rest_patch_stamps_on_a_change_and_not_on_an_echo():
    """#243's round-trip rule: a GET → PATCH that echoes the field is not an edit (#255)."""
    name = _uniq("smi-patch")
    with TestClient(app) as c:
        _login(c)
        sid = c.post("/admin/api/v1/servers", json={
            "name": name, "connect_mode": "tunnel", "engine_url": DEAD_ENGINE,
        }).json()["id"]
        assert _stamp_of(name)[0] is False

        unrelated = c.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": 3})
        assert unrelated.status_code == 200
        assert _stamp_of(name)[0] is False, "an unrelated edit must not retire inference"

        echo = c.get(f"/admin/api/v1/servers/{sid}").json()
        c.patch(f"/admin/api/v1/servers/{sid}", json={"single_model_mode": echo["single_model_mode"]})
        assert _stamp_of(name)[0] is False, "echoing the current value claimed the field"

        c.patch(f"/admin/api/v1/servers/{sid}", json={"single_model_mode": True})
        stamped, flag = _stamp_of(name)
        assert stamped and flag is True, "moving the value is the decision that stamps it"


def test_web_form_stamps_only_when_the_box_moves():
    """The settings form always renders the checkbox, so every Save echoes it (#98's replace
    semantics). Stamping on an echo would let a name fix retire inference forever (#255).
    """
    name = _uniq("smi-web")
    base = {
        "name": name, "engine_url": DEAD_ENGINE, "max_concurrent": "4",
        "node_type": "auto", "share_scope": "owner", "model_access_mode": "blocklist",
    }
    with TestClient(app) as c:
        _login(c)
        sid = c.post("/admin/api/v1/servers", json={
            "name": name, "connect_mode": "tunnel", "engine_url": DEAD_ENGINE,
        }).json()["id"]
        assert _stamp_of(name)[0] is False

        c.post(f"/servers/{sid}", data={**base, "csrf_token": _csrf(c)}, follow_redirects=False)
        assert _stamp_of(name)[0] is False, "a save that left the box off claimed the field"

        c.post(
            f"/servers/{sid}",
            data={**base, "single_model_mode": "true", "csrf_token": _csrf(c)},
            follow_redirects=False,
        )
        stamped, flag = _stamp_of(name)
        assert stamped and flag is True


def test_config_import_stamps_when_it_names_the_flag_and_not_when_it_echoes_it():
    """A declarative document that states the value is a human statement (7680). An export always
    writes the key, so re-importing one's own export restates the current value — that is a round
    trip, not a decision, and must leave inference in place (#255, #243's rule).
    """
    created = _uniq("smi-cfg-new")
    existing = _uniq("smi-cfg-exist")
    with TestClient(app) as c:
        _login(c)
        import_named = c.post("/admin/api/v1/servers", json={
            "name": existing, "connect_mode": "tunnel", "engine_url": DEAD_ENGINE,
        })
        assert import_named.status_code == 201

        r = c.post("/admin/api/v1/config?format=json", json={"servers": [
            {"name": created, "connect_mode": "tunnel", "engine_url": DEAD_ENGINE,
             "single_model_mode": True},
        ]})
        assert r.status_code == 200, r.text
        assert _stamp_of(created)[0] is True, "a document naming the flag is an instruction"

        silent = _uniq("smi-cfg-silent")
        r = c.post("/admin/api/v1/config?format=json", json={"servers": [
            {"name": silent, "connect_mode": "tunnel", "engine_url": DEAD_ENGINE},
        ]})
        assert r.status_code == 200, r.text
        assert _stamp_of(silent)[0] is False, "a document that says nothing opted the server out"

        # Re-import the export's own value: an echo, so no stamp.
        export = c.get("/admin/api/v1/config").json()
        entry = next(s for s in export["servers"] if s["name"] == existing)
        r = c.post("/admin/api/v1/config?format=json", json={"servers": [{
            "name": existing, "connect_mode": "tunnel", "engine_url": DEAD_ENGINE,
            "single_model_mode": entry["single_model_mode"],
        }]})
        assert r.status_code == 200, r.text
        assert _stamp_of(existing)[0] is False, "re-importing an export claimed the flag"

        # Moving it is a decision.
        r = c.post("/admin/api/v1/config?format=json", json={"servers": [{
            "name": existing, "connect_mode": "tunnel", "engine_url": DEAD_ENGINE,
            "single_model_mode": True,
        }]})
        assert r.status_code == 200, r.text
        assert _stamp_of(existing)[0] is True


def test_mcp_create_omits_the_field_rather_than_answering_it():
    """`false` and "not asked" are different answers, and the MCP tool must send only one of them.

    A `null` in the payload would be a validation error and a `false` would be an answer that
    stamps the field, so omitting means leaving the key out of the body entirely.
    """
    calls: list[dict] = []

    class Spy:
        async def create_server(self, **fields):
            calls.append(fields)
            return {"id": 1}

    async def _go() -> None:
        mcp = build_server(Spy())  # type: ignore[arg-type]
        await mcp.call_tool("create_server", {"name": "smi-a", "connect_mode": "tunnel"})
        await mcp.call_tool(
            "create_server", {"name": "smi-b", "connect_mode": "tunnel", "single_model_mode": True}
        )

    asyncio.run(_go())
    assert len(calls) == 2
    assert "single_model_mode" not in calls[0], "an omitted flag must not be sent as a default"
    assert calls[1]["single_model_mode"] is True


# --------------------------------------------------------------------------- what the surfaces say
def test_get_server_reports_the_provenance_and_flips_when_a_human_takes_over():
    async def _go() -> None:
        app_ = _lmstudio_app({"hot": "loaded", "cold": "not-loaded"}, ["hot", "cold"])
        async with _engine(app_) as sid:
            await discover_server(sid)
            async with get_session_factory()() as session:
                from buncha_ai.admin.servers import _to_out

                srv = await session.get(Server, sid)
                assert srv is not None
                # #332: `_to_out` requires the server's matrix document, so this reads the rows this
                # fingerprint cycle actually wrote rather than inventing an empty one.
                out = _to_out(srv, 2, owner_active=True, route_matrix=await load_matrix(session, sid))
                assert out.single_model_mode is True
                assert out.single_model_inferred is True
                assert "one model resident" in (out.single_model_evidence or "")

                srv.single_model_mode = False
                srv.single_model_human_set_at = utcnow()
                session.add(srv)
                await session.commit()
                out = _to_out(srv, 2, owner_active=True, route_matrix=await load_matrix(session, sid))

            assert out.single_model_inferred is False, "a human value still read as inferred"
            assert out.single_model_evidence is not None, "the evidence vanished with the marker"

    asyncio.run(_go())


def test_the_card_says_who_decided_in_each_of_the_three_states():
    """#255's review point: an inferred behaviour nobody can see is indistinguishable from a bug."""
    inferred = _uniq("smi-card-inferred")
    async def _seed(name: str, *, mode: bool, inferred_at: object, evidence: str, human: object):
        owner = await _owner_id()
        async with get_session_factory()() as session:
            session.add(Server(
                owner_id=owner, name=name, connect_mode=ConnectMode.tunnel,
                engine_url=DEAD_ENGINE, share_scope=ShareScope.owner,
                single_model_mode=mode, single_model_inferred_at=inferred_at,
                single_model_evidence=evidence, single_model_human_set_at=human,
            ))
            await session.commit()

    asyncio.run(_seed(inferred, mode=True, inferred_at=utcnow(),
                      evidence="LM Studio reports one model resident while 3 are advertised (#255)",
                      human=None))
    with TestClient(app) as c:
        _login(c)
        html = c.get("/servers").text
        assert "The router turned this on from what your engine reported" in html
        assert "one model resident" in html

    chosen = _uniq("smi-card-human")
    asyncio.run(_seed(chosen, mode=True, inferred_at=utcnow(),
                      evidence="LM Studio reports one model resident while 3 are advertised (#255)",
                      human=utcnow()))
    with TestClient(app) as c:
        _login(c)
        html = c.get("/servers").text
        assert "Your setting — the router inferred this flag once at registration" in html

    stated_absence = _uniq("smi-card-none")
    asyncio.run(_seed(stated_absence, mode=False, inferred_at=utcnow(),
                      evidence="llama.cpp keeps one model resident by default, but it publishes no "
                              "load state (#255)", human=None))
    with TestClient(app) as c:
        _login(c)
        html = c.get("/servers").text
        assert "Nothing was inferred, so the flag is off" in html
        assert "prior rather than an observation" in html or "publishes no load state" in html


def test_the_edits_trail_names_the_router_as_the_actor():
    """A row whose actor is a person who did not make the change is the failure the nullable
    `actor_id` exists to prevent; the trail page explains the kind instead of leaving it uncited.
    """
    captured: dict[str, int] = {}

    async def _go() -> None:
        app_ = _lmstudio_app({"hot": "loaded", "cold": "not-loaded"}, ["hot", "cold"])
        async with _engine(app_) as sid:
            await discover_server(sid)
            captured["sid"] = sid
            from buncha_ai.admin.server_authority import edit_history

            async with get_session_factory()() as session:
                rows = await edit_history(session, sid)
            assert rows, "the inferred write left no trail row"
            assert rows[0]["actor_name"] == INFERENCE_ACTOR_NAME
            assert rows[0]["source"] == EDIT_SOURCE_INFERENCE
            assert rows[0]["source_label"] == "by engine inference"

    asyncio.run(_go())

    sid = captured.get("sid")
    if sid is None:
        pytest.skip("conftest tombstoned the server before the page read; the row assertions passed")
    with TestClient(app) as c:
        _login(c)
        page = c.get(f"/servers/{sid}/edits").text
        assert "the router" in page
        assert "by engine inference" in page


# --------------------------------------------------------------------------- the revision
def test_the_provenance_columns_are_nullable_with_no_default():
    """A pre-existing server means "inference has never run here", not a verdict nobody wrote."""
    table = SQLModel.metadata.tables["server"]
    for column in ("single_model_human_set_at", "single_model_inferred_at", "single_model_evidence"):
        col = table.columns[column]
        assert col.nullable is True, column
        assert col.default is None and col.server_default is None, column
    assert SQLModel.metadata.tables["serveredit"].columns["actor_id"].nullable is True


def test_the_revision_extends_the_head_and_speaks_through_the_helpers():
    """#257's convention: a revision states intent through the guarded helpers, never raw DDL."""
    source = pathlib.Path(os.path.join(VERSIONS_DIR, REVISION_FILE)).read_text()
    assert "down_revision = 'b7d2f1a8c3e6'" in source, "the revision must extend the previous head"
    assert "add_columns_if_missing" in source and "set_column_nullable" in source
    assert "op.add_column" not in source and "op.drop_column" not in source


def test_the_upgrade_makes_a_router_row_possible_and_the_downgrade_removes_it(tmp_path):
    """Round trip over the migration's own operations, on a schema written before #255.

    `actor_id` starts NOT NULL with a real row; the upgrade must keep that row and allow a NULL one,
    and the downgrade must not invent an owner for the router-authored row — it removes it.
    """
    spec = importlib.util.spec_from_file_location(
        "single_model_migration", os.path.join(VERSIONS_DIR, REVISION_FILE)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    engine = sa.create_engine(make_url(f"sqlite:///{tmp_path / 'smi.db'}"))
    md = MetaData()
    legacy = Table(
        "serveredit", md,
        Column("id", Integer, primary_key=True),
        Column("server_id", Integer, nullable=False),
        Column("actor_id", Integer, nullable=False),
        Column("actor_name", String, nullable=False),
        Column("changes_json", String, nullable=False),
        Column("source", String, nullable=True),
        Column("at", String, nullable=False),
        Index("ix_serveredit_actor_id", "actor_id"),
        Index("ix_serveredit_server_at", "server_id", "at"),
    )
    legacy_server = Table(
        "server", md,
        Column("id", Integer, primary_key=True),
        Column("name", String, nullable=False),
        Column("single_model_mode", Integer, nullable=False, server_default=sa.text("0")),
    )
    with engine.begin() as conn:
        md.create_all(conn)
        conn.execute(legacy.insert().values(
            id=1, server_id=1, actor_id=7, actor_name="someone",
            changes_json="[]", source="rest", at="2026-10-01T00:00:00",
        ))
        conn.execute(legacy_server.insert().values(id=1, name="old", single_model_mode=0))

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()

    with engine.connect() as conn:
        cols = {c["name"]: c for c in inspect(conn).get_columns("serveredit")}
        assert cols["actor_id"]["nullable"] is True, "the column stayed NOT NULL"
        assert conn.execute(sa.text(
            "SELECT actor_id FROM serveredit WHERE id = 1"
        )).scalar() == 7, "a pre-existing row was lost by the copy-recreate"
        # The copy-recreate must carry the table's own indexes across — nothing re-asserts them,
        # so this is the only thing standing between a silent index loss and a slow card query.
        names = {i["name"] for i in inspect(conn).get_indexes("serveredit")}
        assert {"ix_serveredit_actor_id", "ix_serveredit_server_at"} <= names, names
        conn.execute(sa.text(
            "INSERT INTO serveredit (id, server_id, actor_id, actor_name, changes_json, source, at)"
            " VALUES (2, 1, NULL, 'the router', '[]', 'engine_inference', '2026-11-01T00:00:00')"
        ))
        conn.commit()
        server_cols = {c["name"] for c in inspect(conn).get_columns("server")}
        assert {"single_model_human_set_at", "single_model_inferred_at", "single_model_evidence"} \
            <= server_cols

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        conn.commit()

    with engine.connect() as conn:
        cols = {c["name"]: c for c in inspect(conn).get_columns("serveredit")}
        assert cols["actor_id"]["nullable"] is False, "downgrade left the column nullable"
        assert conn.execute(sa.text("SELECT COUNT(*) FROM serveredit")).scalar() == 1, \
            "the router-authored row survived a downgrade that cannot name its owner"
        names = {i["name"] for i in inspect(conn).get_indexes("serveredit")}
        assert {"ix_serveredit_actor_id", "ix_serveredit_server_at"} <= names, names
        server_cols = {c["name"] for c in inspect(conn).get_columns("server")}
        assert "single_model_evidence" not in server_cols


def test_the_helpers_leave_an_already_matching_schema_alone(tmp_path):
    """Re-running either direction must skip rather than collide (#257's contract)."""
    spec = importlib.util.spec_from_file_location(
        "smi_repeat", os.path.join(VERSIONS_DIR, REVISION_FILE)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    engine = sa.create_engine(make_url(f"sqlite:///{tmp_path / 'smi-current.db'}"))
    with engine.begin() as conn:
        conn.execute(sa.text(
            "CREATE TABLE serveredit (id INTEGER PRIMARY KEY, server_id INTEGER NOT NULL,"
            " actor_id INTEGER, actor_name TEXT NOT NULL, changes_json TEXT NOT NULL,"
            " source TEXT, at TEXT NOT NULL)"
        ))
        conn.execute(sa.text(
            "CREATE TABLE server (id INTEGER PRIMARY KEY, name TEXT NOT NULL,"
            " single_model_mode INTEGER NOT NULL DEFAULT 0, single_model_human_set_at DATETIME,"
            " single_model_inferred_at DATETIME, single_model_evidence TEXT)"
        ))
    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()
    columns = {c["name"]: c for c in inspect(engine).get_columns("serveredit")}
    assert columns["actor_id"]["nullable"] is True
