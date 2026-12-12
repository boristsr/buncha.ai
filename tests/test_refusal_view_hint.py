"""#699: a refusal says where the caller's own fleet stands.

The live evidence is 43 `model_unavailable` refusals on 2026-12-02 for the pool
`boristsr/qwen-flash-next`, each carrying an admission note of
`3:not_advertised 4:not_advertised 16:not_advertised 17:not_advertised 1:offline 5:offline 6:offline
7:offline 8:not_shared …`. The router had behaved correctly — the caller's online machines advertised
none of the pool's models and the machines that did hold them were offline — but the answer was only
"The model's server is temporarily unavailable; retry later", which reads as a routing failure. What
the caller needed was which of the two facts it was, and, for a private key, that the key itself is
the restriction.

Covers: the two clauses the 503 gains and their singular forms, the privacy clause on the 404, the
pool-shaped case the report was actually written from, the keyless caller keeping #32's sentence
unchanged, and the privacy 404 naming nobody outside the caller's own view.
"""
from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from fastapi.testclient import TestClient

from buncha_ai.auth.keys import KeyPrincipal, anonymous_principal
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ConnectMode,
    KeyPriority,
    Server,
    ServerModel,
    ServerStatus,
    ShareScope,
    User,
    VirtualProfile,
    VirtualStrategy,
)
from buncha_ai.proxy.eligibility import resolve_candidates_full
from buncha_ai.proxy.errors import OpenAIAPIError

DEAD_ENGINE = "http://127.0.0.1:59999"
PLAIN_503 = "The model's server is temporarily unavailable; retry later"


@pytest.fixture(autouse=True)
def _ensure_schema():
    """Start the app once per test so create_all + the bootstrap admin exist before direct DB use."""
    with TestClient(app):
        yield


# --------------------------------------------------------------------------- seeding helpers
def _tag() -> str:
    return uuid.uuid4().hex[:8]


def _user(username: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            u = User(username=username, password_hash="x", is_admin=False, is_active=True)
            s.add(u)
            await s.commit()
            await s.refresh(u)
            return u.id

    return asyncio.run(_go())


def _server(owner_id: int, name: str, *, status: ServerStatus = ServerStatus.online,
            scope: ShareScope = ShareScope.all) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            srv = Server(owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                         engine_url=DEAD_ENGINE, share_scope=scope, status=status)
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            return srv.id

    return asyncio.run(_go())


def _model(server_id: int, model_id: str) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            s.add(ServerModel(server_id=server_id, model_id=model_id))
            await s.commit()

    asyncio.run(_go())


def _profile(owner_id: int, name: str, entries: list[str]) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            p = VirtualProfile(owner_id=owner_id, name=name, strategy=VirtualStrategy.any,
                               entries_json=json.dumps([{"model": m} for m in entries]),
                               share_scope=ShareScope.owner)
            s.add(p)
            await s.commit()
            await s.refresh(p)
            return p.id

    return asyncio.run(_go())


# --------------------------------------------------------------------------- observation helpers
def _ask(user_id: int, requested: str, *, privacy: bool = False):
    """The candidates, or the refusal the door raised instead of them."""
    principal = KeyPrincipal(key_id=1, user_id=user_id, priority=KeyPriority.medium,
                             privacy_mode=privacy, is_admin=False)

    async def _go():
        async with get_session_factory()() as s:
            return await resolve_candidates_full(s, principal, requested)

    try:
        return asyncio.run(_go())
    except OpenAIAPIError as exc:
        return exc


def _ask_anonymous(requested: str):
    """#208's keyless caller: no account, so no view of its own to describe."""
    principal = anonymous_principal("127.0.0.1")

    async def _go():
        async with get_session_factory()() as s:
            return await resolve_candidates_full(s, principal, requested)

    try:
        return asyncio.run(_go())
    except OpenAIAPIError as exc:
        return exc


# --------------------------------------------------------------------------- the 503 gains the caller's own fact
def test_no_live_server_in_view_says_the_callers_fleet_is_down() -> None:
    """One degraded host that holds the model and nothing else live: the outage is the caller's."""
    me = _user(f"down{_tag()}")
    model = f"m{_tag()}"
    # Both rows `degraded`: for a direct server an `offline` status is still routable (§11), so the
    # mark the health loop writes is what actually empties a caller's view.
    dead = _server(me, f"dead{_tag()}", status=ServerStatus.degraded)
    _server(me, f"also{_tag()}", status=ServerStatus.degraded)
    _model(dead, model)

    err = _ask(me, model)
    assert isinstance(err, OpenAIAPIError) and err.status == 503
    assert err.code == "model_unavailable"
    assert err.message == PLAIN_503 + " None of the servers this key can use is online."
    assert err.headers.get("Retry-After") is not None  # #32's advice is untouched


def test_a_privacy_key_hears_the_same_fact_about_its_owners_servers() -> None:
    """The same outage through a private key: the clause names the view the credential has."""
    me = _user(f"priv{_tag()}")
    dead = _server(me, f"dead{_tag()}", scope=ShareScope.owner)
    model = f"m{_tag()}"
    _model(dead, model)
    _set_status(dead, ServerStatus.degraded)

    err = _ask(me, model, privacy=True)
    assert isinstance(err, OpenAIAPIError) and err.status == 503
    assert err.message == PLAIN_503 + " None of its owner's servers is online."


def test_live_servers_that_do_not_serve_the_model_are_said() -> None:
    """The #699 shape: online machines exist, none of them offers the model the host holds."""
    me = _user(f"mix{_tag()}")
    _server(me, f"liveA{_tag()}")
    _server(me, f"liveB{_tag()}")
    dead = _server(me, f"dead{_tag()}")
    model = f"m{_tag()}"
    _model(dead, model)
    _set_status(dead, ServerStatus.degraded)

    err = _ask(me, model)
    assert isinstance(err, OpenAIAPIError) and err.status == 503
    assert err.message == (
        PLAIN_503 + " Other servers this key can use are online but do not serve this model."
    )


def test_one_live_server_that_does_not_serve_the_model_is_said_in_the_singular() -> None:
    me = _user(f"sing{_tag()}")
    _server(me, f"live{_tag()}")
    dead = _server(me, f"dead{_tag()}")
    model = f"m{_tag()}"
    _model(dead, model)
    _set_status(dead, ServerStatus.degraded)

    err = _ask(me, model)
    assert isinstance(err, OpenAIAPIError) and err.status == 503
    assert err.message == (
        PLAIN_503 + " Another server this key can use is online but does not serve this model."
    )


def test_the_pool_case_from_the_report_routes_nothing_and_says_why() -> None:
    """The reported request: a private key, a pool whose models sit only on its owner's dead rows.

    The pool is asked by its `username/name` prefix, which is how the maintainer addressed it. Two
    live servers advertise none of the pool's models, one offline row holds them — the admission note
    that the live fleet recorded for those 43 refusals, reproduced as rows.
    """
    me = _user(f"team{_tag()}")
    _server(me, f"liveA{_tag()}", scope=ShareScope.owner)
    _server(me, f"liveB{_tag()}", scope=ShareScope.owner)
    dead = _server(me, f"dead{_tag()}", scope=ShareScope.owner)
    first, second = f"m1{_tag()}", f"m2{_tag()}"
    _model(dead, first)
    _model(dead, second)
    _set_status(dead, ServerStatus.degraded)
    pool = _profile(me, f"team{_tag()}", [first, second])
    assert pool

    err = _ask(me, _profile_name(me, pool), privacy=True)
    assert isinstance(err, OpenAIAPIError) and err.status == 503
    assert err.code == "model_unavailable"
    assert err.message == PLAIN_503 + " Its owner's other servers are online but do not serve this model."


def test_a_keyless_caller_keeps_the_plain_sentence() -> None:
    """#208: a keyless request has no account and therefore no view — so nothing is asserted about one."""
    me = _user(f"anon{_tag()}")
    dead = _server(me, f"dead{_tag()}", scope=ShareScope.all)
    model = f"m{_tag()}"
    _model(dead, model)
    _set_status(dead, ServerStatus.degraded)

    err = _ask_anonymous(model)
    assert isinstance(err, OpenAIAPIError) and err.status == 503
    assert err.message == PLAIN_503


# --------------------------------------------------------------------------- the 404 names the key's restriction
def test_a_private_key_is_told_its_restriction_rather_than_a_bare_404() -> None:
    """The other half of the report: a pool member hosted only outside the key's own view."""
    me = _user(f"mine{_tag()}")
    other = _user(f"theirs{_tag()}")
    own_live = _server(me, f"own{_tag()}", scope=ShareScope.owner)
    assert own_live
    theirs = _server(other, f"theirs{_tag()}", scope=ShareScope.all)
    model = f"m{_tag()}"
    _model(theirs, model)

    err = _ask(me, model, privacy=True)
    assert isinstance(err, OpenAIAPIError) and err.status == 404
    assert err.code == "model_not_found"
    assert err.message == (
        f"The model '{model}' is not available to this key: "
        "this key is restricted to its owner's servers, and none of them serves it"
    )


def test_the_hint_names_nobody_outside_the_callers_view() -> None:
    """#206's line held: the clause is about the caller's credential, not about somebody else's machine."""
    me = _user(f"quiet{_tag()}")
    other = _user(f"secretoner{_tag()}")
    theirs = _server(other, f"secretmachine{_tag()}", scope=ShareScope.all)
    model = f"m{_tag()}"
    _model(theirs, model)

    err = _ask(me, model, privacy=True)
    assert isinstance(err, OpenAIAPIError) and err.status == 404
    assert "secretmachine" not in err.message
    assert "secretoner" not in err.message


def test_a_normal_key_sees_no_restriction_clause_it_cannot_act_on() -> None:
    """An unshared model on somebody else's server stays the plain 404 — the caller has no lever here."""
    me = _user(f"plain{_tag()}")
    other = _user(f"theirs{_tag()}")
    theirs = _server(other, f"theirs{_tag()}", scope=ShareScope.owner)
    model = f"m{_tag()}"
    _model(theirs, model)

    err = _ask(me, model)
    assert isinstance(err, OpenAIAPIError) and err.status == 404
    assert err.message == f"The model '{model}' is not available to this key"


def test_a_resolvable_request_is_unaffected() -> None:
    """No hint anywhere on the success path: a live host answers with candidates, not prose."""
    me = _user(f"ok{_tag()}")
    live = _server(me, f"live{_tag()}", scope=ShareScope.owner)
    model = f"m{_tag()}"
    _model(live, model)

    cands, profile = _ask(me, model)
    assert profile is None and len(cands) == 1
    assert cands[0][0].id == live


# --------------------------------------------------------------------------- row reads
def _set_status(server_id: int, status: ServerStatus) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            srv = await s.get(Server, server_id)
            srv.status = status
            s.add(srv)
            await s.commit()

    asyncio.run(_go())


def _profile_name(owner_id: int, profile_id: int) -> str:
    """`<username>/<pool>` — the prefixed form the report addressed the pool with."""
    async def _go() -> str:
        async with get_session_factory()() as s:
            owner = await s.get(User, owner_id)
            p = await s.get(VirtualProfile, profile_id)
            return f"{owner.username}/{p.name}"

    return asyncio.run(_go())
