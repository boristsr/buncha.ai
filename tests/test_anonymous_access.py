"""Keyless inference access (#208): the switch, its address cap, and what a keyless caller may do.

The switch ships **off**, so a deployment's default answer to a request with no credential is
today's `401 missing_key`. When it is on, the caller it admits has no key and no account, and the
tests below pin what follows from that: the narrowest view in the router (`all` servers, no
profiles), the queue tier below every credentialed request with the client's priority header
ignored, no pin and no response chain, and the mandatory address bucket as its only limit.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select
from structlog.testing import capture_logs

from llm_router import models
from llm_router.admin.config_io import _apply_settings
from llm_router.auth.keys import KeyPrincipal, anonymous_principal
from llm_router.config import Settings, get_settings
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import (
    ConnectionPin,
    ConnectMode,
    KeyPriority,
    Server,
    ServerModel,
    ServerUser,
    Setting,
    ShareScope,
    User,
    VirtualProfile,
    VirtualStrategy,
)
from llm_router.proxy import ratelimit
from llm_router.proxy import realtime as realtime_module
from llm_router.proxy import router as router_module
from llm_router.proxy.eligibility import authorized_servers, resolve_candidates_full
from llm_router.proxy.errors import OpenAIAPIError
from llm_router.routing import sticky
from llm_router.routing.pins import pin_table
from llm_router.routing.priority import ANONYMOUS_RANK, priority_rank
from llm_router.routing.scheduler import QueueEntry, ServerScheduler
from llm_router.security import hash_password
from llm_router.settings_runtime import (
    ANON_GUARD_KEY,
    ANON_KEY,
    RUNTIME_SETTINGS,
    anonymous_access_allowed,
    load_runtime_settings,
    reset_runtime_settings,
    set_runtime_setting,
)

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59999"  # live-by-status, unreachable-by-address (§6.5 candidate)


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
    result = {"settings": 0}
    with capture_logs() as logs:
        asyncio.run(_apply_settings({ANON_KEY: True, "server_name": "imported"}, result))

    assert result["settings"] == 1  # the harmless key applied
    assert get_settings().server_name == "imported"
    assert get_settings().allow_anonymous_access is False
    skips = [e for e in logs if e["event"] == "config_setting_skipped"]
    assert [e["key"] for e in skips] == [ANON_KEY]
    assert ANON_GUARD_KEY in skips[0]["reason"]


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


async def test_a_keyless_waiter_never_takes_the_owner_pass():
    """The owner pass is an account's privilege (§6.1): a waiter whose `user_id` is None matches
    no server owner, so it queues on the shared heap and the owner drains ahead of it."""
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
    assert [e.user_id for e in sched.owner_heap] == [100]
    assert [e.user_id for e in sched.shared_heap] == [None]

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

    async def fake_acquire(server, user_id, rank, model="", family="", disconnect_check=None):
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
    """A pin is keyed on (key, model). Recording one for a caller with no key would send every
    later stranger to whichever server the last one happened to reach — the opposite of isolation."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        server_id = _seed_server("pin-server", _admin_id(), ShareScope.all)
        key_id = c.post("/admin/api/v1/keys", json={"name": "pin-key"}).json()["id"]

    asyncio.run(pin_table.set(None, "m", server_id, 30))
    assert pin_table.get(None, "m") is None
    assert _row_count(ConnectionPin) == 0
    # A real key is unaffected: the same call with an id still pins and persists.
    asyncio.run(pin_table.set(key_id, "m", server_id, 30))
    assert pin_table.get(key_id, "m") == server_id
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
