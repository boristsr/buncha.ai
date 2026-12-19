"""Keyless inference access (#208): the switch, its address cap, what a keyless caller may reach,
and what it leaves in the ledger.

The switch ships **off**, so a deployment's default answer to a request with no credential is
today's `401 missing_key`. When it is on, the caller it admits has no key and no account, and the
tests below pin what follows from that: the narrowest view in the router (`all` servers, no
profiles), the queue tier below every credentialed request with the client's priority header
ignored, no pin and no response chain, the mandatory address bucket as its only limit, and an
`auth_source` marker so a server owner can tell "nobody had a key" apart from a row an older router
left unattributed. The last two groups guard the door itself (#208): the tier is a `KeyPriority`
member so the rank table stays total and no write path may mint it onto a credential — not the REST
schema, not the admin form, not a header, not the key page's option list — and the request size is
bounded by a cap with no off state, refused before routing on every door that admits keyless traffic.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import uuid
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from sqlalchemy import Column, Integer, MetaData, String, Table, inspect
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateTable
from sqlmodel import select
from structlog.testing import capture_logs

from buncha_ai import models
from buncha_ai.admin.config_io import _apply_settings, import_result
from buncha_ai.auth.keys import KeyPrincipal, anonymous_principal, clear_key_cache
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.config import Settings, get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    AUTH_SOURCE_ANONYMOUS,
    AUTH_SOURCE_KEY,
    ClientKey,
    ConnectionPin,
    ConnectMode,
    KeyPriority,
    RequestLog,
    Server,
    ServerModel,
    ServerUser,
    Setting,
    ShareScope,
    User,
    VirtualProfile,
    VirtualStrategy,
    utcnow,
)
from buncha_ai.monitor import analytics
from buncha_ai.proxy import ratelimit
from buncha_ai.proxy import realtime as realtime_module
from buncha_ai.proxy import router as router_module
from buncha_ai.proxy.eligibility import authorized_servers, resolve_candidates_full
from buncha_ai.proxy.errors import OpenAIAPIError
from buncha_ai.routing import sticky
from buncha_ai.routing.log_writer import flush_logs
from buncha_ai.routing.pins import pin_table
from buncha_ai.routing.priority import ANONYMOUS_RANK, priority_rank
from buncha_ai.routing.scheduler import QueueEntry, ServerScheduler
from buncha_ai.security import hash_password
from buncha_ai.settings_runtime import (
    ANON_GUARD_KEY,
    ANON_KEY,
    RUNTIME_SETTINGS,
    anonymous_access_allowed,
    load_runtime_settings,
    reset_runtime_settings,
    set_runtime_setting,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59999"  # live-by-status, unreachable-by-address (§6.5 candidate)
VERSIONS_DIR = os.path.abspath(
    os.path.join(__file__, "..", "..", "packages", "router", "alembic", "versions")
)


# --------------------------------------------------------------------------- helpers
def _ensure_admin() -> None:
    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                session.add(User(
                    username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True
                ))
                await session.commit()

    asyncio.run(_go())


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _csrf(client: TestClient) -> str:
    client.get("/login")
    return client.cookies.get("lr_csrf") or ""


def _flash_error(html: str) -> str:
    """The rendered error paragraph — the only place a refusal can reach an operator."""
    marker = 'class="flash flash-error">'
    start = html.index(marker) + len(marker)
    return html[start:html.index("</div>", start)]


def _override_rows() -> dict[str, object]:
    async def _go() -> dict[str, object]:
        factory = get_session_factory()
        async with factory() as session:
            return {r.key: r.value_json for r in (await session.exec(select(Setting))).all()}

    return asyncio.run(_go())


def _user_id(username: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            row = (await s.exec(select(User).where(User.username == username))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _admin_id() -> int:
    return _user_id(ADMIN_USER)


def _key_names() -> list[str]:
    """Every key row that exists, so a refused mint can be proved to have written nothing."""
    async def _go() -> list[str]:
        async with get_session_factory()() as s:
            return [k.name for k in (await s.exec(select(ClientKey))).all()]

    return asyncio.run(_go())


def _force_priority(name: str, value: str) -> None:
    """Set a key's stored `priority` to something no write path can produce (#208).

    Raw SQL, because that is the only way to reach the state a modelled tier has to survive: the REST
    schema, the admin form and the header parser all refuse `anonymous`, so a row holding it exists
    only because somebody edited the database. SQLite neither enforces the column's declared width
    nor constrains the value, so such an edit succeeds.
    """
    async def _go() -> None:
        async with get_session_factory()() as s:
            await s.exec(sa.text("UPDATE clientkey SET priority = :p WHERE name = :n"),
                         params={"p": value, "n": name})
            await s.commit()

    asyncio.run(_go())


def _create_user(client: TestClient, username: str, password: str) -> int:
    client.get("/servers")  # a csrf cookie for the create form
    r = client.post(
        "/users",
        data={"username": username, "password": password,
              "csrf_token": client.cookies.get("lr_csrf") or ""},
        follow_redirects=False,
    )
    assert r.status_code in (200, 303), r.text
    return _user_id(username)


def _seed_server(name: str, owner_id: int, share: ShareScope = ShareScope.owner) -> int:
    """A live direct-mode server, written the way discovery would leave it."""
    async def _go() -> int:
        async with get_session_factory()() as s:
            srv = Server(
                owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                engine_url=DEAD_ENGINE, share_scope=share,
            )
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            assert srv.id is not None
            return srv.id

    return asyncio.run(_go())


def _seed_model(server_id: int, model_id: str) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            s.add(ServerModel(server_id=server_id, model_id=model_id))
            await s.commit()

    asyncio.run(_go())


def _seed_profile(owner_id: int, name: str, model_ids: list[str], share: ShareScope) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            p = VirtualProfile(
                owner_id=owner_id, name=name, strategy=VirtualStrategy.any,
                entries_json=json.dumps([{"model": m} for m in model_ids]), share_scope=share,
            )
            s.add(p)
            await s.commit()
            await s.refresh(p)
            assert p.id is not None
            return p.id

    return asyncio.run(_go())


def _grant(server_id: int, user_id: int) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            s.add(ServerUser(server_id=server_id, user_id=user_id))
            await s.commit()

    asyncio.run(_go())


def _enable_anonymous(cap: int = 60) -> None:
    """Turn the switch on the way the ticket requires: the address cap first, then the switch.

    Going through `set_runtime_setting` is the point — it runs the pair rule, so a test that
    reaches the admitted state has actually satisfied it rather than edited the live object.
    """
    settings = get_settings()
    settings.rate_limit_per_ip_unauth_per_min = cap
    asyncio.run(set_runtime_setting(ANON_KEY, True))
    assert anonymous_access_allowed(settings) is True


def _credentialed(user_id: int, *, priority: KeyPriority = KeyPriority.medium) -> KeyPrincipal:
    return KeyPrincipal(
        key_id=user_id, user_id=user_id, priority=priority,
        privacy_mode=False, is_admin=False,
    )


def _eligible(principal: KeyPrincipal) -> set[int | None]:
    """Server ids the principal may route through — `None` ids cannot happen, and the sets the
    tests compare against are built from seeded rows, so the annotation just keeps mypy honest."""
    async def _go() -> set[int | None]:
        async with get_session_factory()() as s:
            return {srv.id for srv in await authorized_servers(s, principal)}

    return asyncio.run(_go())


def _row_count(table) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            return len((await s.exec(select(table))).all())

    return asyncio.run(_go())


@pytest.fixture(autouse=True)
def _pair_at_env_defaults():
    """Both keys start and end at their env/default values with no override rows.

    The cached ``Settings`` instance is process-global and routing reads it live, so an override
    left behind by one test would decide the next one's answer. ``reset_runtime_settings`` drops
    every row and restores every field from ``Settings()``, which here means the cap is ``0`` —
    the suite's env value — so a test that wants the pair satisfied has to raise the cap itself.
    """
    asyncio.run(reset_runtime_settings())
    yield
    asyncio.run(reset_runtime_settings())


# --------------------------------------------------------------------------- the default
def test_keyless_access_ships_off_and_is_runtime_editable():
    """Asserted from the field default, not this process's settings, the same way #212's defaults
    are pinned: conftest zeroes the cap, so only the source-level default proves the pair is off
    out of the box. Being in ``RUNTIME_SETTINGS`` is what makes it flip-able without a restart."""
    assert Settings.model_fields[ANON_KEY].default is False
    assert ANON_KEY in RUNTIME_SETTINGS
    assert anonymous_access_allowed(Settings()) is False


def test_the_read_path_needs_both_keys_not_just_the_switch():
    """One predicate serves both the save-time refusal and the request path, and it is the pair:
    a switch that is on beside a cap of 0 must read as *off*, because that is the configuration
    the ticket forbids. The request path in the next commit asks exactly this question."""
    both_on = SimpleNamespace(**{ANON_KEY: True, ANON_GUARD_KEY: 60})
    uncapped = SimpleNamespace(**{ANON_KEY: True, ANON_GUARD_KEY: 0})
    credentialed_only = SimpleNamespace(**{ANON_KEY: False, ANON_GUARD_KEY: 60})
    assert anonymous_access_allowed(both_on) is True
    assert anonymous_access_allowed(uncapped) is False
    assert anonymous_access_allowed(credentialed_only) is False


def test_a_keyless_request_still_answers_401_while_the_switch_is_off():
    """The unchanged half of the ticket: off means byte-for-byte today's answer, on every door."""
    _ensure_admin()
    assert anonymous_access_allowed(get_settings()) is False
    with TestClient(app) as c:
        r = c.post("/v1/chat/completions", json={"model": "anything", "messages": []})
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "missing_key"
        assert c.get("/v1/models").status_code == 401


# --------------------------------------------------------------------------- the pair rule
def test_the_switch_refuses_to_turn_on_without_an_address_cap():
    """The refusal has to name both keys and say what to do, and it has to write nothing: an
    operator who is refused must not find a half-applied configuration waiting on the page."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        refused = c.put("/admin/api/v1/settings", json={ANON_KEY: True})
        assert refused.status_code == 422
        detail = refused.json()["detail"]
        assert ANON_KEY in detail and ANON_GUARD_KEY in detail
        assert "unlimited per source address" in detail

        body = c.get("/admin/api/v1/settings").json()
        assert ANON_KEY not in body["overrides"]
        assert body["effective"][ANON_KEY] is False
        assert anonymous_access_allowed(get_settings()) is False
        assert _override_rows().get(ANON_KEY) is None


def test_the_cap_refuses_to_go_to_zero_while_keyless_access_is_on():
    """Un-pairing the two keys works in the other direction too, and the rule is a pair rather
    than a lock: turning keyless access off first is the documented way through."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        assert c.put("/admin/api/v1/settings", json={ANON_GUARD_KEY: 30}).status_code == 200
        on = c.put("/admin/api/v1/settings", json={ANON_KEY: True})
        assert on.status_code == 200
        assert on.json()["effective"][ANON_KEY] is True
        assert anonymous_access_allowed(get_settings()) is True

        refused = c.put("/admin/api/v1/settings", json={ANON_GUARD_KEY: 0})
        assert refused.status_code == 422
        assert ANON_KEY in refused.json()["detail"]
        after = c.get("/admin/api/v1/settings").json()
        assert after["effective"][ANON_GUARD_KEY] == 30  # nothing was applied
        assert anonymous_access_allowed(get_settings()) is True

        # Off first, then the cap: both writes succeed, so an operator can close the door.
        assert c.put("/admin/api/v1/settings", json={ANON_KEY: None}).status_code == 200
        assert c.put("/admin/api/v1/settings", json={ANON_GUARD_KEY: 0}).status_code == 200
        assert anonymous_access_allowed(get_settings()) is False


def test_resetting_the_cap_to_its_env_default_is_refused_too():
    """``null`` drops an override rather than writing a value (#121), so the Reset path is a second
    way to leave keyless traffic uncapped: this suite's env cap is ``0``, which is precisely the
    default a deployment can carry. A refused reset must leave the override in place."""
    assert Settings().rate_limit_per_ip_unauth_per_min == 0
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        c.put("/admin/api/v1/settings", json={ANON_GUARD_KEY: 30})
        c.put("/admin/api/v1/settings", json={ANON_KEY: True})

        refused = c.put("/admin/api/v1/settings", json={ANON_GUARD_KEY: None})
        assert refused.status_code == 422
        assert "cannot become 0" in refused.json()["detail"]
        body = c.get("/admin/api/v1/settings").json()
        assert body["overrides"][ANON_GUARD_KEY] == 30
        assert get_settings().rate_limit_per_ip_unauth_per_min == 30


def test_the_reset_button_flashes_the_pair_rule_instead_of_answering_500():
    """#282: `POST /settings/reset/{key}` caught only `KeyError`, and #208's pair rule runs against
    the **env default** the key is restored to, so resetting the cap while keyless access is on
    escaped the handler as a `ValueError` and FastAPI rendered a 500. The rule's message exists to
    answer exactly this operator and was never shown. The neighbouring surfaces already handle it —
    REST `null` is a 422 naming both keys, the whole-form post flashes it — so the button was the
    only door that broke. Nothing was lost by the 500: the rule refuses before the row is deleted.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        c.put("/admin/api/v1/settings", json={ANON_GUARD_KEY: 30})
        c.put("/admin/api/v1/settings", json={ANON_KEY: True})

        refused = c.post(
            f"/settings/reset/{ANON_GUARD_KEY}",
            data={"csrf_token": _csrf(c)},
            follow_redirects=False,
        )
        assert refused.status_code == 303, "a refused reset redirects with a flash, not a 500"
        flash = _flash_error(c.get("/settings").text)
        assert ANON_KEY in flash and ANON_GUARD_KEY in flash

        # The override survives, and keyless traffic keeps its cap: the refusal happened before the row went.
        assert c.get("/admin/api/v1/settings").json()["overrides"][ANON_GUARD_KEY] == 30
        assert get_settings().rate_limit_per_ip_unauth_per_min == 30
        assert anonymous_access_allowed(get_settings()) is True


def test_the_settings_page_flashes_the_pair_rule_not_a_generic_invalid_value():
    """A refusal about two settings cannot be reported as "Invalid value for
    ``allow_anonymous_access``" — that points an operator at the knob they were told not to touch.
    The flash carries the rule, including the other key's name."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        r = c.post(
            "/settings",
            data={"csrf_token": _csrf(c), ANON_KEY: "on"},
            follow_redirects=False,
        )
        assert r.status_code == 303
        page = c.get("/settings").text
        flash = _flash_error(page)
        assert "Keyless access needs an address cap beside it" in flash
        assert ANON_GUARD_KEY in flash
        assert ANON_KEY not in c.get("/admin/api/v1/settings").json()["overrides"]


# --------------------------------------------------------------------------- stored pairs
def test_a_stored_pair_that_cannot_be_served_is_forced_off_and_said_aloud():
    """Rows written by an older release, a direct database edit, or a partial config import can
    hold "on" beside a cap of 0. The read path is where that is caught: the row is left alone — an
    operator's intent is not silently rewritten — this process serves the old ``401``, and every
    boot logs why."""
    _ensure_admin()
    settings = get_settings()
    settings.rate_limit_per_ip_unauth_per_min = 30
    asyncio.run(set_runtime_setting(ANON_KEY, True))  # legal while the cap is up
    settings.rate_limit_per_ip_unauth_per_min = 0  # the cap goes away underneath it

    with capture_logs() as logs:
        applied = asyncio.run(load_runtime_settings())

    assert applied[ANON_KEY] is False
    assert settings.allow_anonymous_access is False
    assert anonymous_access_allowed(settings) is False
    events = [e for e in logs if e["event"] == "anonymous_access_left_off"]
    assert len(events) == 1, events
    assert ANON_GUARD_KEY in events[0]["reason"]
    # The row survives, so raising the cap restores the access the operator asked for.
    assert _override_rows()[ANON_KEY] == "true"


def test_a_config_import_skips_the_key_and_keeps_the_reason():
    """One refused key must not fail a whole import (§10.2), but skipping keyless access is not
    the same kind of skip as a typo'd key: the log line has to carry the reason, or an operator
    reading an imported document cannot tell the two apart."""
    result = import_result(model_sections=False)
    with capture_logs() as logs:
        asyncio.run(_apply_settings({ANON_KEY: True, "server_name": "imported"}, result))

    assert result["settings"] == 1  # the harmless key applied
    assert get_settings().server_name == "imported"
    assert get_settings().allow_anonymous_access is False
    skips = [e for e in logs if e["event"] == "config_setting_skipped"]
    assert [e["key"] for e in skips] == [ANON_KEY]
    assert ANON_GUARD_KEY in skips[0]["reason"]
    # #279's refusal is a different kind of skip, and neither key here is posture: the policy refusal
    # above must not read as a protection being withheld, or an operator chasing one will hunt the
    # other.
    assert result["posture_skipped"] == 0 and result["posture_applied"] == 0
    assert not [e for e in logs if e["event"] == "config_posture_skipped"]


# --------------------------------------------------------------------------- what a keyless caller may reach
def test_a_keyless_caller_sees_only_servers_shared_with_everyone():
    """#208's confinement, on the one function every routing and listing path funnels through.

    ``owner`` and ``specific`` are grants to a named account, and privacy mode confines a key to
    its owner's servers; a caller with no account has no answer to any of those, so only the scope
    that literally means "everyone" survives. A credentialed grantee of the same server is
    unaffected — this is a narrower view, not a changed rule.
    """
    _ensure_admin()
    admin = _admin_id()
    with TestClient(app) as c:
        _login(c)
        friend = _create_user(c, "anonfriend", "anonfriend-pass")

    shared = _seed_server("anon-shared", admin, ShareScope.all)
    others_shared = _seed_server("anon-others", friend, ShareScope.all)
    private = _seed_server("anon-private", admin)
    granted = _seed_server("anon-granted", admin, ShareScope.specific)
    _grant(granted, friend)

    assert _eligible(anonymous_principal(None)) == {shared, others_shared}
    assert private not in _eligible(anonymous_principal(None))
    assert granted not in _eligible(anonymous_principal(None))
    # The account-scoped rules still work for a real key: the grantee sees the `specific` server,
    # and a privacy-mode key still never leaves its own owner's servers.
    assert _eligible(_credentialed(friend)) == {shared, others_shared, granted}
    assert _eligible(KeyPrincipal(
        key_id=friend, user_id=friend, priority=KeyPriority.medium, privacy_mode=True, is_admin=False
    )) == {others_shared}


def test_a_keyless_listing_offers_shared_models_and_no_profiles():
    """``GET /v1/models`` narrows by the same rule, because it asks the same question — and a
    profile shared with everyone is still not offered: it is a pool someone chose, not a model an
    engine hosts. The credentialed listing is unchanged."""
    _ensure_admin()
    admin = _admin_id()
    with TestClient(app) as c:
        _login(c)
        shared = _seed_server("list-shared", admin, ShareScope.all)
        _seed_model(shared, "open-model")
        private = _seed_server("list-private", admin)
        _seed_model(private, "private-model")
        _seed_profile(admin, "sharedpool", ["open-model"], ShareScope.all)

        _enable_anonymous()
        key = c.post("/admin/api/v1/keys", json={"name": "anon-list"}).json()["key"]

        keyless = c.get("/v1/models")
        assert keyless.status_code == 200  # the switch is on, so a keyless listing answers
        ids = {entry["id"] for entry in keyless.json()["data"]}
        assert ids == {"list-shared/open-model"}

        credentialed = c.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
        assert credentialed.status_code == 200
        full = {entry["id"] for entry in credentialed.json()["data"]}
        assert {"list-shared/open-model", "list-private/private-model", "admin/sharedpool"} <= full


def test_a_profile_is_never_requestable_without_an_account():
    """A profile's access is per account, so the answer for a keyless caller is "not accessible"
    even when its scope is ``all`` — and resolution refuses it exactly like an unknown model."""
    _ensure_admin()
    admin = _admin_id()
    shared = _seed_server("pool-shared", admin, ShareScope.all)
    _seed_model(shared, "pool-model")
    _seed_profile(admin, "everyone", ["pool-model"], ShareScope.all)

    async def _resolve(principal: KeyPrincipal) -> OpenAIAPIError | None:
        async with get_session_factory()() as s:
            try:
                cands, profile = await resolve_candidates_full(s, principal, "everyone")
            except OpenAIAPIError as exc:
                return exc
            assert profile is not None and cands
            return None

    refused = asyncio.run(_resolve(anonymous_principal(None)))
    assert refused is not None and refused.status == 404
    assert asyncio.run(_resolve(_credentialed(admin))) is None


# --------------------------------------------------------------------------- where it queues
def test_a_keyless_request_ranks_below_every_credentialed_combination():
    """The credentialed table is 1..9 with `(low, low)` at the bottom, so 10 is the only rank
    that sits behind *all* of them — whatever the keyless client claims in its header."""
    credentialed = {
        priority_rank(key, request)
        for key in (KeyPriority.high, KeyPriority.medium, KeyPriority.low)
        for request in (KeyPriority.high, KeyPriority.medium, KeyPriority.low)
    }
    assert credentialed == set(range(1, 10))
    assert max(credentialed) + 1 == ANONYMOUS_RANK
    for claimed in (KeyPriority.high, KeyPriority.medium, KeyPriority.low):
        assert priority_rank(None, claimed) == ANONYMOUS_RANK


def test_no_key_can_be_minted_with_the_keyless_tier():
    """The tier is where a keyless request queues, not something a key may hold (#208).

    Minting it onto a credential would hand that key the rank-10 position its credential exists to
    avoid, and would put the marker the ledger uses to mean "no credential" on a row that *is* a
    credential. Both write paths refuse it, and by the same rule: the REST schema answers 422 with
    the reason, and the admin form refuses server-side because its `<select>` only hides the option
    rather than forbidding a crafted post. Nothing is stored either way.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        r = c.post("/admin/api/v1/keys", json={"name": "rest-tier", "priority": "anonymous"})
        assert r.status_code == 422
        assert "keyless queue tier" in r.text, "the refusal must say why, not just list the enum"

        form = c.post("/keys", data={"csrf_token": _csrf(c), "name": "form-tier",
                                     "priority": "anonymous"}, follow_redirects=False)
        assert form.status_code == 303
        assert "Anonymous is the keyless queue tier and cannot be given to a key." in _flash_error(
            c.get("/keys").text
        )

        minted = _key_names()
        assert "rest-tier" not in minted and "form-tier" not in minted


def test_the_key_form_refuses_an_unknown_priority_instead_of_raising():
    """`priority` is validated where it is received (#208).

    `KeyPriority(priority)` used to raise on anything outside the enum — a hand-posted form value,
    a browser extension, a tampered request — and the operator got a 500 with the key unminted and
    no explanation. An unrecognised value is now the same kind of refusal as the keyless tier: a
    redirect, a flash naming the three legal values, and no row written.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        r = c.post("/keys", data={"csrf_token": _csrf(c), "name": "bogus-tier",
                                  "priority": "urgent"}, follow_redirects=False)
        assert r.status_code == 303, "an invalid form value is a refusal, not a server error"
        assert "Priority must be high, medium or low." in _flash_error(c.get("/keys").text)
        assert "bogus-tier" not in _key_names()


def test_the_key_page_offers_no_keyless_tier_option():
    """The create-key form lists the three mintable priorities and no fourth (#208).

    The member exists in the model so the rank table stays total, which is exactly the kind of change
    that leaks a new option into a `<select>` rendered from the enum. This page hardcodes its
    options, so the assertion is on the rendered HTML rather than on `KeyPriority`."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        page = c.get("/keys").text
        for value in ("high", "medium", "low"):
            assert f'value="{value}"' in page
        assert 'value="anonymous"' not in page


def test_the_keys_page_shows_no_part_of_a_key_value():
    """#675: the keys list renders **no** fragment of a client key — not even the prefix it used to.

    The page carried a `Prefix` column printing `key_prefix`, which is the scheme plus the first
    eight characters of the secret body (`sk-lr-` + 8 of the 43). The maintainer's rule is that no
    part of a key value is displayed at all: a partial display is still a display of secret material,
    and the mint response is the one place the value appears (#64). "How much of it is safe" has no
    better answer than none, so the column is gone rather than trimmed.

    The assertion is on the rendered page rather than on the model, because the thing that regressed
    was presentation: `key_prefix` still exists on the row and still reaches the REST surface for a
    caller that wants it, so a test reading the schema would pass while the page leaked again. Both
    tables are checked — the revoked one carried the same column, and a dead token's opening
    characters are still secret characters."""
    _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        _login(c)
        minted = c.post("/admin/api/v1/keys", json={"name": f"noshow-{tag}"})
        assert minted.status_code == 201, minted.text
        raw = minted.json()["key"]
        key_id = minted.json()["id"]
        # The head the old column printed: everything after `sk-lr-`, eight secret characters of it
        # (`auth/tokens.key_prefix`). The scheme is not secret, so the check is on the body.
        _, _, body = raw.partition("-")
        inner = body.split("-", 1)
        leaked_head = (inner[1] if len(inner) == 2 else inner[0])[:8]
        assert len(leaked_head) == 8, "the fixture key is shorter than a real one; the test is vacuous"

        page = c.get("/keys")
        assert page.status_code == 200
        text = page.text
        assert f"noshow-{tag}" in text, "the row must still be listed — it is the key's *name*"
        assert leaked_head not in text, (
            f"the keys page leaked {len(leaked_head)} characters of the key's secret body")
        assert raw not in text
        # Neither table's header may name the column any more.
        assert ">Prefix<" not in text
        assert "key_prefix" not in text

        # A revoked key is listed in its own table, which had the same column.
        revoked = c.post(f"/keys/{key_id}/revoke", data={"csrf_token": _csrf(c)})
        assert revoked.status_code in (200, 303), revoked.text
        after = c.get("/keys").text
        assert leaked_head not in after, "the revoked table leaked the same characters"
        assert f"noshow-{tag}" in after, "a revoked key stays listed for attribution (#80)"


def test_the_doc_claim_names_the_snippets_page_as_the_one_page_that_prints_a_prefix():
    """`docs/security.md` must not claim a wider rule than the code honours.

    The paragraph #675 added said "the page never renders it", which was false the day it was
    written: `/keys/{id}/config` prints `(prefix sk-lr-XXXXXXXX…)` beside the `export` line, on
    purpose, because that page is where an operator who lost the mint response works out which of
    their keys a client holds. A doc that overstates a security rule is worse than no doc — the next
    reader trusts the sentence and stops looking, so the claim is pinned here to the two facts that
    make it true: the **list** renders nothing, and the snippets page is named as the exception.

    This reads the rendered page, not the prose, for the same reason the test above does: prose can
    be edited into truthfulness without the code changing, and the code is what leaks.
    """
    _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        _login(c)
        minted = c.post("/admin/api/v1/keys", json={"name": f"docclaim-{tag}"})
        assert minted.status_code == 201, minted.text
        raw = minted.json()["key"]
        key_id = minted.json()["id"]
        _, _, body = raw.partition("-")
        inner = body.split("-", 1)
        leaked_head = (inner[1] if len(inner) == 2 else inner[0])[:8]
        assert len(leaked_head) == 8, "the fixture key is shorter than a real one; the test is vacuous"

        # Fact one: the list renders no fragment (the assertion the test above already makes, kept
        # here so a regression in either page fails a test that names this doc's claim).
        assert leaked_head not in c.get("/keys").text

        # Fact two: the snippets page is the exception, and it is gated. An account that does not
        # own the key is refused rather than shown the fragment.
        snippets = c.get(f"/keys/{key_id}/config")
        assert snippets.status_code == 200, snippets.text
        assert leaked_head in snippets.text, (
            "the doc names the snippets page as the one page that prints a prefix; it prints none, "
            "so the doc is describing a page that does not exist")

        # The gate, measured rather than read: a second account asking for someone else's key is
        # refused. Without this the exception is a hole, and the doc's word "gated" is a lie.
        other = f"docclaim-other-{tag}"
        created = c.post("/admin/api/v1/users",
                         json={"username": other, "password": "docclaim-pass-1234"})
        assert created.status_code == 201, created.text

    # A fresh client, the way `test_server_sharing.py` switches account: a `TestClient` keeps one
    # cookie jar, so signing the second account in on the admin's client leaves whichever
    # `set_session_cookie` ran last in force — and an admin passes the ownership check, which is how
    # this first "measured" the gate by never leaving the account that owns the exception.
    with TestClient(app) as other_client:
        _login_as(other_client, other, "docclaim-pass-1234")
        me = other_client.get("/admin/api/v1/me").json()
        assert me["username"] == other and me["is_admin"] is False, (
            "the test never left the owning account, so the gate below proves nothing")
        # The refusal is a redirect to `/keys` with a flash, and `TestClient` follows redirects by
        # default — so the status read here is the *landing page's*, 200, not the refusal's. What
        # proves the gate is where it landed and what the landing page holds: the outsider's own
        # keys list, and neither this key's name nor its prefix anywhere on it.
        refused = other_client.get(f"/keys/{key_id}/config")
        assert refused.status_code == 200, refused.text
        assert "Client Keys" in refused.text, "the non-owner was not bounced to the keys list"
        assert f"docclaim-{tag}" not in refused.text, "the outsider was shown the owner's key"
        assert leaked_head not in refused.text, (
            "the snippets page's prefix reached an account that does not own the key")


def test_a_key_row_holding_the_keyless_tier_degrades_rather_than_failing(monkeypatch):
    """A `priority` written straight into the database queues at 10 instead of breaking admission.

    Nothing mints `anonymous`, so a row holding it can only come from a direct edit — and before the
    tier was a model member that row could not load at all (`KeyPriority("anonymous")` raised), while
    a member outside the rank table would raise on the lookup instead. The real door is the test: the
    key still authenticates, its `x-priority: high` still means high as *its own* request priority,
    and the combined rank is the keyless tier — the position the stored value claims, not a 500.
    """
    _ensure_admin()
    admin = _admin_id()
    server = _seed_server("tier-server", admin, ShareScope.all)
    _seed_model(server, "tier-model")

    seen: list[tuple[int | None, int]] = []

    # Stands in for `acquire_slot` with its full signature, so a new parameter on the real one fails
    # here rather than being quietly swallowed by a `**kwargs` fake. `conv_id` (#446) is the caller's
    # conversation, which the queue reads only to count waiters on a residency pair; `patience` (#616)
    # is the caller's own ceiling over its whole life, which the queue may shorten its wait to;
    # `startable_elsewhere` (#876) is the walk's answer to "could a candidate you have not tried begin
    # this now", which the queue acts on only by declining to enqueue — and these fakes never enqueue, so
    # they ignore it. Nothing on this page of the door depends on any of the three, and the assertion
    # below is about `user_id` and `rank`.
    async def fake_acquire(server, user_id, rank, model="", family="", disconnect_check=None,
                           allowed=frozenset(), stand=None, hold_wait=None,
                           key_id=None, waiting_bound=None, conv_id=None, patience=None,
                           must_queue=False, startable_elsewhere=None):
        seen.append((user_id, rank))
        raise OpenAIAPIError(503, "stopped by test", "server_error", code="queue_full")

    monkeypatch.setattr(router_module, "acquire_slot", fake_acquire)

    with TestClient(app) as c:
        _login(c)
        key = c.post(
            "/admin/api/v1/keys", json={"name": "edited-key", "priority": "high"}
        ).json()["key"]
        _force_priority("edited-key", "anonymous")
        clear_key_cache()  # the cached principal still carries the minted priority

        r = c.post(
            "/v1/chat/completions",
            json={"model": "tier-model", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {key}", "x-priority": "high"},
        )
    assert r.status_code == 503, "the stored tier is admitted, not a server error"
    assert seen == [(admin, ANONYMOUS_RANK)]


async def test_a_keyless_waiter_never_takes_the_owner_rung():
    """SPEC-P1's rung is an account's privilege (§9): a waiter whose `user_id` is None matches no server
    owner, so it has no lift, and #208's keyless rank sits in the bottom band waiting behind the
    credentialed traffic of that band."""
    sched = ServerScheduler(server_id=1, owner_id=100, max_concurrent=1)
    assert sched.try_acquire()  # one slot, so both waiters queue

    loop = asyncio.get_running_loop()

    def waiter(rank: int, user_id: int | None, seq: int) -> QueueEntry:
        return QueueEntry(
            rank=rank, enqueue_time=0.0, seq=seq, future=loop.create_future(), user_id=user_id
        )

    keyless = waiter(ANONYMOUS_RANK, None, 1)
    owner = waiter(9, 100, 2)  # the *bottom* credentialed rank, so rank alone cannot decide it
    sched.enqueue(keyless)
    sched.enqueue(owner)
    # One queue for the fleet (#393), so the ladder is a key rather than two heaps. Asserted here
    # because the release below can only show the rung working, not that the key — not a rank
    # coincidence — is what made it: both waiters are in the bottom band, and only one can carry
    # the owner flag.
    assert sched._ladder_order(owner) < sched._ladder_order(keyless)

    sched.release()  # the freed slot goes to the owner's waiter, not to the keyless one
    assert owner.future.done()
    assert not keyless.future.done()


def test_the_door_gives_a_keyless_request_no_priority_of_its_own(monkeypatch):
    """`x-priority: high` must not lift a keyless request (#208). Captured at the one call that
    decides queue order, with the slot grant short-circuited so no engine is dialled."""
    _ensure_admin()
    admin = _admin_id()
    shared = _seed_server("rank-shared", admin, ShareScope.all)
    _seed_model(shared, "rank-model")

    seen: list[tuple[int | None, int]] = []

    async def fake_acquire(server, user_id, rank, model="", family="", disconnect_check=None,
                           allowed=frozenset(), stand=None, hold_wait=None,
                           key_id=None, waiting_bound=None, conv_id=None, patience=None,
                           must_queue=False, startable_elsewhere=None):
        seen.append((user_id, rank))
        raise OpenAIAPIError(503, "stopped by test", "server_error", code="queue_full")

    monkeypatch.setattr(router_module, "acquire_slot", fake_acquire)

    body = {"model": "rank-model", "messages": [{"role": "user", "content": "hi"}]}
    with TestClient(app) as c:
        _login(c)
        _enable_anonymous()
        r = c.post("/v1/chat/completions", json=body, headers={"x-priority": "high"})
        assert r.status_code == 503
        assert seen == [(None, ANONYMOUS_RANK)]  # no account, keyless tier, header ignored

        # The same header on a high-priority key still means what it says: (high, high) = rank 1.
        key = c.post("/admin/api/v1/keys", json={"name": "rank-key", "priority": "high"}).json()["key"]
        seen.clear()
        r = c.post(
            "/v1/chat/completions", json=body,
            headers={"Authorization": f"Bearer {key}", "x-priority": "high"},
        )
        assert r.status_code == 503
        assert seen == [(admin, 1)]


# --------------------------------------------------------------------------- what it cannot hold
def test_a_keyless_request_holds_no_pin():
    """A pin is keyed on (conversation, model) (#868), and keyless traffic resolves no conversation.

    The identity instrument is scoped away from anonymous callers (#208), so this population — plus the
    single-shot routes #690 excludes — is the one the table must refuse on both ends: recording a pin
    against no conversation would send every later stranger to whichever server the last one happened to
    reach, and reading one back would hand a stranger an affinity it never earned. The old version of this
    rule was about the credential; the ruling's "trust the inference" is that there is no fallback to the
    credential on either side of it either.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        server_id = _seed_server("pin-server", _admin_id(), ShareScope.all)

    pin_table.set(None, "m", server_id, 30)
    assert pin_table.get(None, "m") is None
    assert _row_count(ConnectionPin) == 0
    # A caller that does have a conversation is unaffected: the same call with an id still pins and
    # persists, and the id is the only identity the row needs (#868 drops the key foreign key).
    pin_table.set("conv-keyed", "m", server_id, 30)
    assert pin_table.get("conv-keyed", "m") == server_id
    assert asyncio.run(pin_table.flush_pending()) == 1  # #396: the persist is deferred to the writer
    assert _row_count(ConnectionPin) == 1


def test_a_keyless_caller_cannot_continue_or_read_a_response_chain():
    """A response id is a capability. A keyless caller records no chain (the dispatch skips it),
    so it has none of its own — and continuing or reading someone else's is refused the same way
    another *key* is, without confirming that the id exists."""
    _ensure_admin()
    admin = _admin_id()
    shared = _seed_server("chain-shared", admin, ShareScope.all)
    _seed_model(shared, "chain-model")
    asyncio.run(sticky.record("resp_owned_by_a_key", shared, admin, "chain-model"))

    _enable_anonymous()
    with TestClient(app) as c:
        cont = c.post("/v1/responses", json={
            "model": "chain-model", "previous_response_id": "resp_owned_by_a_key",
            "input": "continue",
        })
        assert cont.status_code == 400
        assert cont.json()["error"]["code"] == "previous_response_id_not_found"

        read = c.get("/v1/responses/resp_owned_by_a_key")
        assert read.status_code == 404
        assert read.json()["error"]["code"] == "response_not_found"


# --------------------------------------------------------------------------- what bounds it
def test_keyless_traffic_is_bounded_by_the_address_bucket_and_by_no_other():
    """The pair rule's purpose, measured on the wire: an admitted keyless request is charged to
    the unauthenticated address bucket and never refunded, while the two buckets that describe a
    credential — the key's own cap and the authenticated-address cap — do not apply to it."""
    _ensure_admin()
    shared = _seed_server("cap-shared", _admin_id(), ShareScope.all)
    _seed_model(shared, "cap-model")
    settings = get_settings()
    settings.rate_limit_per_ip_unauth_per_min = 2  # the mandatory anonymous cap
    settings.allow_anonymous_access = True
    settings.rate_limit_per_key_per_min = 1  # would throttle a key after one request
    settings.rate_limit_per_ip_per_min = 1  # opt-in, and only ever for authenticated traffic
    ratelimit.reset_rate_limiter()
    try:
        with TestClient(app) as c:
            for _ in range(2):
                assert c.get("/v1/models").status_code == 200
            third = c.get("/v1/models")
            assert third.status_code == 429
            assert third.json()["error"]["code"] == "rate_limit_exceeded_unauth_ip"
            assert "retry-after" in third.headers
    finally:
        ratelimit.reset_rate_limiter()


KEYLESS_SIZE_KEY = "anonymous_max_request_body_bytes"
GENERAL_SIZE_KEY = "max_request_body_bytes"


def test_the_keyless_body_cap_bounds_something_and_cannot_be_turned_off():
    """A default of unlimited would make this knob a lie (#208's decision).

    The public door has no account and no quota behind it, and its rate bucket says only how often a
    client may ask, so the size bound is the one place where "0 means off" cannot be the convention.
    The floor is 1 MB — roughly a quarter of a million characters of prompt, past any context window —
    and the default sits at it, strictly below the general cap so a deployment that turns the switch on
    has a bound the moment it does.
    """
    assert Settings.model_fields[KEYLESS_SIZE_KEY].default == 1_048_576
    assert Settings.model_fields[KEYLESS_SIZE_KEY].default < Settings.model_fields[GENERAL_SIZE_KEY].default, \
        "a keyless cap at or above the general one bounds nothing"
    value_type, low, high = RUNTIME_SETTINGS[KEYLESS_SIZE_KEY]
    assert value_type is int
    assert low == 1_048_576, "the cap has no off state"
    assert high == 1_073_741_824

    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        for rejected in (0, 1024, 524_288):
            r = c.put("/admin/api/v1/settings", json={KEYLESS_SIZE_KEY: rejected})
            assert r.status_code == 422, f"{rejected} bytes would remove the bound"
        assert KEYLESS_SIZE_KEY not in _override_rows()
        accepted = c.put("/admin/api/v1/settings", json={KEYLESS_SIZE_KEY: 4_194_304})
        assert accepted.status_code == 200
        assert accepted.json()["effective"][KEYLESS_SIZE_KEY] == 4_194_304


def test_a_keyless_body_is_capped_before_routing_and_a_key_is_not(monkeypatch):
    """The size half of the public door's bounds, measured on the wire (#208).

    Three things make this a bound rather than a hint, and all three are checked: the refusal is
    raised where the body is read, so no queue slot is taken, no eligibility decision is made and no
    engine is dialled; it is the same OpenAI-shaped 413 the general cap has always used, on the
    Anthropic door too in its own envelope; and the identical body on a key is not refused at all,
    because the tighter ceiling belongs to the keyless door rather than to the model.
    """
    _ensure_admin()
    admin = _admin_id()
    shared = _seed_server("size-shared", admin, ShareScope.all)
    _seed_model(shared, "size-model")

    dispatched: list[str] = []

    async def fake_acquire(server, user_id, rank, model="", family="", disconnect_check=None,
                           allowed=frozenset(), stand=None, hold_wait=None,
                           key_id=None, waiting_bound=None, conv_id=None, patience=None,
                           must_queue=False, startable_elsewhere=None):
        dispatched.append("slot")
        raise OpenAIAPIError(503, "stopped by test", "server_error", code="queue_full")

    monkeypatch.setattr(router_module, "acquire_slot", fake_acquire)

    settings = get_settings()
    original = settings.anonymous_max_request_body_bytes
    settings.anonymous_max_request_body_bytes = 4096
    big = {"model": "size-model", "messages": [{"role": "user", "content": "x" * 9_000}]}
    try:
        with TestClient(app) as c:
            _login(c)
            key = c.post("/admin/api/v1/keys", json={"name": "size-key"}).json()["key"]

            # The switch off keeps today's answer: no credential is refused as `missing_key`, and the
            # size of what it carries is never looked at.
            assert anonymous_access_allowed(settings) is False
            off = c.post("/v1/chat/completions", json=big)
            assert off.status_code == 401 and off.json()["error"]["code"] == "missing_key"

            _enable_anonymous()
            refused = c.post("/v1/chat/completions", json=big)
            assert refused.status_code == 413
            err = refused.json()["error"]
            assert err["type"] == "invalid_request_error" and err["code"] == "request_too_large"
            assert "4 KB limit for requests without a client key" in err["message"], \
                "the answer must name the ceiling it hit and that a key lifts it"
            assert dispatched == [], "refused before routing: no slot, no eligibility, no engine"

            # Not chat-only: the embeddings door and the Anthropic door answer the same condition in
            # their own envelopes.
            embedding = c.post("/v1/embeddings", json={"model": "size-model", "input": "y" * 9_000})
            assert embedding.status_code == 413
            assert embedding.json()["error"]["code"] == "request_too_large"
            anth = c.post("/v1/messages", json={"model": "size-model", "max_tokens": 8,
                                               "messages": [{"role": "user", "content": "z" * 9_000}]})
            assert anth.status_code == 413
            assert anth.json()["error"]["type"] == "request_too_large"
            assert "without a client key" in anth.json()["error"]["message"]

            # The same body with a credential is routed, not refused. The engine is unreachable
            # by design, so the answer is upstream — which is proof it got that far.
            dispatched.clear()
            keyed = c.post("/v1/chat/completions", json=big,
                           headers={"Authorization": f"Bearer {key}"})
            assert keyed.status_code != 413
            assert dispatched == ["slot"]
    finally:
        settings.anonymous_max_request_body_bytes = original


def test_raising_the_keyless_cap_past_the_general_cap_does_not_loosen_the_door():
    """The smaller of the two caps is what binds, so the public door can never outgrow the fleet (#208).

    An operator may legitimately want the keyless door to accept the same body size as everything
    else. Setting it above `max_request_body_bytes` must therefore change nothing — and the refusal
    has to say the general limit was hit rather than claim the keyless ceiling, or an operator
    debugging it is sent to the wrong knob.
    """
    _ensure_admin()
    shared = _seed_server("size-ceiling", _admin_id(), ShareScope.all)
    _seed_model(shared, "size-model")

    settings = get_settings()
    originals = (settings.max_request_body_bytes, settings.anonymous_max_request_body_bytes)
    settings.max_request_body_bytes = 8_388_608  # 8 MB
    settings.anonymous_max_request_body_bytes = 67_108_864  # 64 MB, far past it
    _enable_anonymous()
    big = {"model": "size-model", "messages": [{"role": "user", "content": "x" * 9_000_000}]}
    try:
        with TestClient(app) as c:
            r = c.post("/v1/chat/completions", json=big)
            assert r.status_code == 413
            message = r.json()["error"]["message"]
            assert "8 MB limit" in message
            assert "without a client key" not in message, "the general cap is the one that bound"
    finally:
        settings.max_request_body_bytes, settings.anonymous_max_request_body_bytes = originals


def test_the_realtime_socket_stays_credentialed_while_the_switch_is_on():
    """One door is deliberately left closed: a realtime session holds a server slot for minutes,
    so a keyless one would let strangers occupy a fleet indefinitely. Behaviourally this is the
    realtime suite's own `401 missing_key` assertions; what this pins is that #208's switch was
    never wired into that handshake at all."""
    _enable_anonymous()
    assert anonymous_access_allowed(get_settings()) is True
    source = Path(realtime_module.__file__).read_text()
    assert "anonymous_principal" not in source
    assert "anonymous_access_allowed" not in source


# --------------------------------------------------------------------------- what it leaves behind
def _login_as(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": username, "password": password,
              "csrf_token": client.cookies.get("lr_csrf") or ""},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _seed_log(server_id: int | None, *, auth_source: str | None, model: str,
              user_id: int | None = None, key_id: int | None = None) -> None:
    """One ledger row written the way the request path would, minus the engine hop.

    `auth_source=None` is deliberate in one test below: it is what every row written before #208
    exists looks like, so a test can say "history is not reinterpreted" rather than assume it.
    """
    async def _go() -> None:
        async with get_session_factory()() as s:
            s.add(RequestLog(
                ts=utcnow(), model_requested=model, model_resolved=model,
                user_id=user_id, key_id=key_id, server_id=server_id, status=200,
                latency_ms=120, prompt_tokens=5, completion_tokens=7,
                auth_source=auth_source, client_ip="203.0.113.9",
            ))
            await s.commit()

    asyncio.run(_go())


def _seed_key(user_id: int, name: str) -> int:
    """A key row, written the way minting would (`admin/keys.py`) so a ledger row can point at it."""
    async def _go() -> int:
        async with get_session_factory()() as s:
            key = ClientKey(user_id=user_id, name=name,
                            key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-anon")
            s.add(key)
            await s.commit()
            await s.refresh(key)
            assert key.id is not None
            return key.id

    return asyncio.run(_go())


def _log_rows(model: str) -> list[RequestLog]:
    async def _go() -> list[RequestLog]:
        async with get_session_factory()() as s:
            return list((await s.exec(
                select(RequestLog).where(RequestLog.model_requested == model)
            )).all())

    return asyncio.run(_go())


def _analytics_rows(fn: Callable[..., Any], user_id: int | None) -> list[dict]:
    """One of the analytics reads, over a window wide enough for rows stamped just now."""
    async def _go() -> list[dict]:
        async with get_session_factory()() as s:
            rows: list[dict] = await fn(s, since=utcnow() - timedelta(hours=1),
                                        user_id=user_id, limit=1000)
            return rows

    return asyncio.run(_go())


def _table_after(html: str, heading: str) -> str:
    """One page table, so a "renders as anonymous" assertion is about that column and not the page."""
    start = html.index(heading)
    return html[start:html.index("</table>", start)]


def _request_row(html: str, model: str) -> str:
    """The request-log row for `model`, from its `<tr>` up to its model cell."""
    start = html.index(f"<td>{model}</td>")
    return html[html.rindex("<tr>", 0, start):start]


def test_the_ledger_column_is_nullable_with_no_default():
    """A row written before #208 must mean "not recorded", never either answer (#66's discipline
    applied to an identity): an old deployment's history is not keyless traffic."""
    column = models.SQLModel.metadata.tables["requestlog"].columns["auth_source"]
    assert column.nullable is True
    assert column.default is None and column.server_default is None


def test_a_keyless_request_is_written_to_the_ledger_as_anonymous():
    """End to end: what the four log sites record for a caller with no credential.

    The engine here is a dead address, so the row is a real dispatch attempt rather than a dict
    built by hand — the same path a served request takes. `request_priority` is null as well: the
    client's `x-priority` was ignored, and the neutral weight the request routed on exists only for
    candidate scoring (#66 refuses writing a value no client asked for)."""
    _ensure_admin()
    admin = _admin_id()
    shared = _seed_server("ledger-shared", admin, ShareScope.all)
    _seed_model(shared, "ledger-model")
    body = {"model": "ledger-model", "messages": [{"role": "user", "content": "hi"}]}

    with TestClient(app) as c:
        _login(c)
        _enable_anonymous()
        c.post("/v1/chat/completions", json=body, headers={"x-priority": "high"})
        raw = c.post("/admin/api/v1/keys", json={"name": "ledger-key"}).json()["key"]
        c.post("/v1/chat/completions", json=body, headers={"Authorization": f"Bearer {raw}"})
    asyncio.run(flush_logs())

    rows = _log_rows("ledger-model")
    anon = [r for r in rows if r.auth_source == AUTH_SOURCE_ANONYMOUS]
    keyed = [r for r in rows if r.auth_source == AUTH_SOURCE_KEY]
    assert anon and keyed, "one of the two requests left no ledger row"
    assert {r.auth_source for r in rows} == {AUTH_SOURCE_ANONYMOUS, AUTH_SOURCE_KEY}
    assert all(r.key_id is None and r.user_id is None for r in anon)
    assert all(r.request_priority is None for r in anon), \
        "the ignored header must not be recorded as a priority nobody asked for"
    assert all(r.user_id == admin and r.key_id is not None for r in keyed)
    # A credentialed request that sent no header records the default weight; the keyless one above
    # sent `x-priority: high` and records nothing, because that header was ignored, not neutral.
    assert {r.request_priority for r in keyed} == {KeyPriority.medium}


def test_an_owner_sees_keyless_traffic_as_anonymous_not_as_another_user():
    """The reason the marker exists.

    A keyless row has no account, so before #208 it fell into #206's masked bucket and an owner read
    it as "another user · 0 account(s)" — a claim that an account exists, and an anonymous stranger's
    load hiding inside their own. The marker makes it its own row for every viewer instead, with the
    figures the owner still needs."""
    _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    owner_name, owner_pass = f"anon-owner-{tag}", f"anon-owner-pass-{tag}"
    with TestClient(app) as c:
        _login(c)
        owner = _create_user(c, owner_name, owner_pass)

    server = _seed_server(f"ledger-owned-{tag}", owner, ShareScope.all)
    key_id = _seed_key(owner, f"ledger-owner-key-{tag}")
    _seed_log(server, auth_source=AUTH_SOURCE_ANONYMOUS, model=f"keyless-{tag}")
    _seed_log(server, auth_source=AUTH_SOURCE_KEY, model=f"keyed-{tag}",
              user_id=owner, key_id=key_id)

    users = _analytics_rows(analytics.usage_by_user, owner)
    anon = [r for r in users if r["anonymous"]]
    assert [r["count"] for r in anon] == [1] and [r["user_id"] for r in anon] == [None]
    assert not any(r["masked"] and r["account_count"] == 0 for r in users), \
        "keyless traffic collapsed into a masked bucket with no account inside it"
    own = next(r for r in users if not r["anonymous"] and not r["masked"])
    assert own["username"] == owner_name and own["count"] == 1

    keys = _analytics_rows(analytics.usage_by_key, owner)
    assert [r["count"] for r in keys if r["anonymous"]] == [1]
    assert not any(r["masked"] and r["key_count"] == 0 for r in keys)
    assert [r["key_id"] for r in keys if r["anonymous"]] == [None], \
        "an anonymous key row must not point at a key id"

    rows = _analytics_rows(analytics.recent_requests, owner)
    mine = next(r for r in rows if r["model"] == f"keyless-{tag}")
    assert mine["anonymous"] is True and mine["masked"] is False
    assert mine["auth_source"] == AUTH_SOURCE_ANONYMOUS
    assert mine["client_ip"] == "203.0.113.9"  # the address is still how an owner diagnoses a source
    keyed = next(r for r in rows if r["model"] == f"keyed-{tag}")
    assert keyed["anonymous"] is False and keyed["auth_source"] == AUTH_SOURCE_KEY


def test_a_row_from_before_the_marker_is_not_relabelled_as_keyless():
    """NULL means "not recorded", and that is a third answer (#66).

    Relabeling unattributed history as keyless would tell an operator their deployment had been
    serving strangers when all the rows say is that an older router wrote them without attribution.
    """
    _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    owner_name, owner_pass = f"anon-legacy-{tag}", f"anon-legacy-pass-{tag}"
    with TestClient(app) as c:
        _login(c)
        owner = _create_user(c, owner_name, owner_pass)

    server = _seed_server(f"ledger-legacy-{tag}", owner, ShareScope.all)
    _seed_log(server, auth_source=None, model=f"legacy-{tag}")

    users = _analytics_rows(analytics.usage_by_user, owner)
    assert not any(r["anonymous"] for r in users), "a pre-#208 row was read as keyless traffic"
    masked = next(r for r in users if r["masked"])
    assert masked["username"] == analytics.OTHER_USER  # today's answer for such a row, unchanged

    row = next(r for r in _analytics_rows(analytics.recent_requests, owner)
               if r["model"] == f"legacy-{tag}")
    assert row["anonymous"] is False and row["auth_source"] is None


def test_the_analytics_and_requests_pages_say_anonymous_rather_than_blank():
    """Both read surfaces: the aggregate rows and the per-attempt row."""
    _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    model = f"shown-{tag}"
    server = _seed_server(f"ledger-shown-{tag}", _admin_id(), ShareScope.all)
    _seed_log(server, auth_source=AUTH_SOURCE_ANONYMOUS, model=model)

    with TestClient(app) as c:
        _login(c)
        analytics_page = c.get("/analytics?window=24").text
        requests_page = c.get("/requests?window=24").text
        rest = c.get("/admin/api/v1/analytics/requests?window=24h&limit=500").json()

    for heading in ("<h2>By user</h2>", "<h2>By API key</h2>"):
        table = _table_after(analytics_page, heading)
        assert '">anonymous</span>' in table, heading
        assert "no account ran them" in table or "presented no key" in table, heading
    row = _request_row(requests_page, model)
    assert row.count(">anonymous</span>") == 2, "the key and user cells do not both say anonymous"
    assert "—" not in row, "a keyless row still reads as an unrecorded identity"

    payload = next(r for r in rest if r["model"] == model)
    assert payload["anonymous"] is True and payload["masked"] is False
    assert payload["auth_source"] == AUTH_SOURCE_ANONYMOUS


# --------------------------------------------------------------------------- the migration
REVISION_FILE = "e7b2d5a8c3f1_auth_source_ledger_column.py"


def test_a_database_written_before_the_column_upgrades_to_rows_that_read_null(tmp_path):
    """The migration's own `upgrade()` against a `requestlog` that predates #208.

    `batch_alter_table` is what SQLite needs to add a column at all, so this runs the revision body
    rather than a hand-written ALTER: an old row must come back as null — no answer recorded — and a
    new row must be able to store either marker, with null and `"anonymous"` staying distinct.
    """
    spec = importlib.util.spec_from_file_location(
        "auth_source_migration", os.path.join(VERSIONS_DIR, REVISION_FILE)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    engine = sa.create_engine(make_url(f"sqlite:///{tmp_path / 'ledger.db'}"))
    legacy = Table(
        "requestlog", MetaData(),
        Column("id", Integer, primary_key=True),
        Column("model_requested", String, nullable=False),
        Column("status", Integer, nullable=False),
        Column("key_id", Integer, nullable=True),
        Column("user_id", Integer, nullable=True),
    )
    with engine.begin() as conn:
        conn.execute(CreateTable(legacy))
        conn.execute(legacy.insert().values(id=1, model_requested="old/row", status=200))

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()

    with engine.connect() as conn:
        column = [c for c in inspect(conn).get_columns("requestlog") if c["name"] == "auth_source"]
        assert column and column[0]["nullable"] is True, "the column is missing or NOT NULL"
        assert conn.execute(sa.text(
            "SELECT auth_source FROM requestlog WHERE id = 1"
        )).scalar() is None, "a pre-#208 row read back as a marker"
        conn.execute(sa.text(
            "INSERT INTO requestlog (id, model_requested, status, auth_source)"
            " VALUES (2, 'keyless/row', 200, 'anonymous')"
        ))
        conn.commit()
        assert conn.execute(sa.text(
            "SELECT auth_source FROM requestlog WHERE id = 2"
        )).scalar() == AUTH_SOURCE_ANONYMOUS
        assert conn.execute(sa.text(
            "SELECT auth_source FROM requestlog WHERE id = 2"
        )).scalar() != conn.execute(sa.text(
            "SELECT auth_source FROM requestlog WHERE id = 1"
        )).scalar(), "a keyless row is indistinguishable from an unrecorded one"
    engine.dispose()
