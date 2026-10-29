"""#247, part B: an unreadable stored engine key says what is wrong, everywhere it can happen.

Before this ticket the one place a stored engine credential was read raised a bare Fernet
`InvalidToken`: through the proxy it became a Starlette 500 naming nothing, discovery and health
probes died inside a broad `except` so a fleet silently stopped reporting, and the warm gate
misread it as a failed model load — a client told to retry a config fault. Covers the named
failure at each call site, the requestlog row, the key-distribution counts, and the drain that
moves rows onto the current engine key (background pass and the admin action alike).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import uuid

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.config import get_settings
from llm_router.db import get_session_factory
from llm_router.engine_key_migration import (
    drain_stored_keys,
    key_usage,
    pending_count,
    reencrypt_stored_keys,
    reset_migration_warnings,
    run_migration_pass,
)
from llm_router.engine_keys import (
    EngineKeyUnreadable,
    decrypt_engine_key,
    encrypt_engine_key,
    misconfigured_error,
    reset_decrypt_failure_log,
    stored_key_id,
)
from llm_router.main import app as router_app
from llm_router.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    RequestLog,
    Server,
    ServerModel,
    ServerStatus,
    ShareScope,
    User,
)
from llm_router.proxy.discovery import discover_server
from llm_router.proxy.engine_state import load_state_map
from llm_router.routing import warmth
from llm_router.security import fernet_key

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
# Port 9 (discard): a direct server pointed here never reaches an engine.
DEAD_ENGINE = "http://127.0.0.1:9/"

ENGINE = "engine-247b-current"
DROPPED = "engine-247b-dropped"
CREDS = "sk-engine-creds"


# --------------------------------------------------------------------------- harness
@contextlib.contextmanager
def _engine_secret(secret: str = ENGINE, previous: list[str] | None = None):
    """Swap the engine key this process accepts, restoring it afterwards.

    Only the engine half moves (#247's point): the session secret keeps the value the suite logs
    in with, so cookies and CSRF tokens are unaffected inside this block.
    """
    settings = get_settings()
    prev = {
        "engine_secret": settings.engine_secret,
        "engine_secret_previous": settings.engine_secret_previous,
    }
    settings.engine_secret = secret
    settings.engine_secret_previous = previous or []
    try:
        yield
    finally:
        for key, value in prev.items():
            setattr(settings, key, value)


def _legacy(plaintext: str) -> str:
    """A row written before #247: a bare Fernet token under the session secret, no key marker."""
    return Fernet(fernet_key(get_settings().session_secret)).encrypt(
        plaintext.encode("utf-8")
    ).decode("ascii")


def _secrets_in_scope() -> tuple[str, ...]:
    """Every secret value a response or log line must never carry."""
    return (get_settings().session_secret, ENGINE, DROPPED, CREDS, "sk-one", "sk-two", "sk-three")


async def _admin_id() -> int:
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        return admin.id


async def _client_key(user_id: int) -> str:
    raw = generate_client_key()
    factory = get_session_factory()
    async with factory() as session:
        session.add(ClientKey(
            user_id=user_id, name=f"key-{uuid.uuid4().hex[:8]}", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=False,
        ))
        await session.commit()
    return raw


async def _online_server(owner_id: int, *, model: str, engine_key_enc: str | None = None,
                         engine_type: str | None = None, single_model_mode: bool = False) -> int:
    """A routable direct server on a dead engine port, carrying `engine_key_enc` verbatim.

    `online` so eligibility lets it through and the proxy reaches `build_client` — where #247's
    failure surfaces — without any test needing a real engine.
    """
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=f"srv-{uuid.uuid4().hex[:8]}",
            connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE, share_scope=ShareScope.all,
            engine_api_key_enc=engine_key_enc, engine_type=engine_type,
            status=ServerStatus.online, single_model_mode=single_model_mode,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        session.add(ServerModel(server_id=server.id, model_id=model))
        await session.commit()
        assert server.id is not None
        return server.id


def _load(server_id: int) -> Server:
    async def _go() -> Server:
        factory = get_session_factory()
        async with factory() as session:
            server = await session.get(Server, server_id)
            assert server is not None
            return server

    return asyncio.run(_go())


def _stored(server_id: int) -> str:
    enc = _load(server_id).engine_api_key_enc
    assert enc is not None
    return enc


def _login(client: TestClient) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _csrf(client: TestClient) -> str:
    client.get("/settings")
    return client.cookies.get("lr_csrf")


def _log_lines(capfd) -> list[dict]:
    """Structured log lines written since the last read (a `capfd` read drains the buffer)."""
    out = []
    for line in capfd.readouterr().out.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            out.append(entry)
    return out


def _logs(capfd, events: set[str]) -> list[dict]:
    """Structured log lines this process has written, filtered by event.

    Read from the captured file descriptor rather than `structlog.testing.capture_logs`: the
    lifespan calls `configure_logging()` with `cache_logger_on_first_use=True`, so a module-level
    logger is bound to the JSON writer on its first use and later `capture_logs()` cannot intercept
    it. The JSON lines are what an operator actually greps, so asserting them is the honest check.
    """
    return [entry for entry in _log_lines(capfd) if entry.get("event") in events]


def _seed_fleet(admin: int) -> tuple[int, int, int]:
    """One server per state: on the active key, written before the split, on a dropped key."""
    with _engine_secret():
        on_active = encrypt_engine_key("sk-one")
        legacy = _legacy("sk-two")
    with _engine_secret(DROPPED):
        orphan = encrypt_engine_key("sk-three")
    ids = [asyncio.run(_online_server(
        admin, model=f"fleet-{uuid.uuid4().hex[:8]}", engine_key_enc=ciphertext
    )) for ciphertext in (on_active, legacy, orphan)]
    return ids[0], ids[1], ids[2]


# --------------------------------------------------------------------------- the proxy's answer
def test_a_proxied_request_answers_the_named_misconfiguration(capfd):
    reset_decrypt_failure_log()
    admin = asyncio.run(_admin_id())
    model = f"orphan-{uuid.uuid4().hex[:8]}"
    with _engine_secret():
        ciphertext = encrypt_engine_key(CREDS)
    with _engine_secret(DROPPED):
        server_id = asyncio.run(_online_server(admin, model=model, engine_key_enc=ciphertext))
        raw = asyncio.run(_client_key(admin))
        server = _load(server_id)
        with TestClient(router_app) as client:
            r = client.post(
                "/v1/chat/completions",
                headers={"authorization": f"Bearer {raw}"},
                json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
            )
    assert r.status_code == 500, r.text
    error = r.json()["error"]
    assert error["code"] == "server_misconfigured"
    assert server.name in error["message"]
    assert "LLM_ROUTER_ENGINE_SECRET_PREVIOUS" in error["message"]
    for secret in _secrets_in_scope():
        assert secret not in r.text  # the diagnosis is a remedy, not a key
    failed = _logs(capfd, {"decrypt_failed"})
    # The startup drain pass reads the same credential, so this server is one of several lines.
    assert failed
    named = next(e for e in failed if e.get("server_name") == server.name)
    assert named["key_id"] == stored_key_id(ciphertext)


def test_the_unreadable_attempt_is_attributed_to_that_server():
    admin = asyncio.run(_admin_id())
    model = f"row-{uuid.uuid4().hex[:8]}"
    with _engine_secret():
        ciphertext = encrypt_engine_key(CREDS)
    with _engine_secret(DROPPED):
        server_id = asyncio.run(_online_server(admin, model=model, engine_key_enc=ciphertext))
        raw = asyncio.run(_client_key(admin))
        with TestClient(router_app) as client:
            client.post("/v1/chat/completions",
                        headers={"authorization": f"Bearer {raw}"},
                        json={"model": model, "messages": [{"role": "user", "content": "hi"}]})
        # The lifespan's shutdown flushes the log queue, so the row is committed by now.

    async def _go() -> list[RequestLog]:
        factory = get_session_factory()
        async with factory() as session:
            return list((await session.exec(
                select(RequestLog).where(RequestLog.model_requested == model)
            )).all())

    rows = asyncio.run(_go())
    assert len(rows) == 1
    row = rows[0]
    assert row.status == 500
    assert row.error_class == "decrypt_failed"
    # Server-attributed on purpose: a credential this router cannot read is that server failing,
    # so per-server failure views must show it (#125's predicate counts it).
    assert row.server_id == server_id


def test_a_readable_key_still_takes_the_normal_path():
    """The named fault must not swallow a healthy server: same shape, readable key → transport."""
    admin = asyncio.run(_admin_id())
    model = f"readable-{uuid.uuid4().hex[:8]}"
    with _engine_secret():
        ciphertext = encrypt_engine_key(CREDS)
        asyncio.run(_online_server(admin, model=model, engine_key_enc=ciphertext))
        raw = asyncio.run(_client_key(admin))
        with TestClient(router_app) as client:
            r = client.post("/v1/chat/completions",
                            headers={"authorization": f"Bearer {raw}"},
                            json={"model": model, "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 502  # the dead engine port, exactly as before #247
    assert "server_misconfigured" not in r.text


# --------------------------------------------------------------------------- discovery / load state / warmth
def test_discovery_reports_the_fault_instead_of_dying_silently(capfd):
    reset_decrypt_failure_log()
    admin = asyncio.run(_admin_id())
    with _engine_secret():
        ciphertext = encrypt_engine_key(CREDS)
    with _engine_secret(DROPPED):
        server_id = asyncio.run(
            _online_server(admin, model=f"disc-{uuid.uuid4().hex[:8]}", engine_key_enc=ciphertext)
        )
        ok = asyncio.run(discover_server(server_id))
    assert ok is False  # the honest probe result: the health loop owns the degraded transition
    failed = _logs(capfd, {"decrypt_failed"})
    assert any(e.get("server_id") == server_id for e in failed)
    assert _load(server_id).status == ServerStatus.online  # discovery does not flip health itself


def test_a_load_state_read_names_the_fault_rather_than_an_unresponsive_engine(capfd):
    reset_decrypt_failure_log()
    admin = asyncio.run(_admin_id())
    with _engine_secret():
        ciphertext = encrypt_engine_key(CREDS)
    with _engine_secret(DROPPED):
        server_id = asyncio.run(_online_server(
            admin, model=f"state-{uuid.uuid4().hex[:8]}", engine_key_enc=ciphertext,
            engine_type="ollama",
        ))
        states = asyncio.run(load_state_map(_load(server_id)))
    assert states is None  # the engine stays opaque this cycle, as a transport failure would
    lines = _log_lines(capfd)
    assert [e["event"] for e in lines if e.get("event") == "decrypt_failed"]
    # The generic line that used to be the only trace would have blamed the engine.
    assert "load_state_read_failed" not in [e["event"] for e in lines]


def test_the_warm_gate_does_not_call_a_config_fault_a_warming_model():
    reset_decrypt_failure_log()
    warmth.reset()
    admin = asyncio.run(_admin_id())
    model = f"warm-{uuid.uuid4().hex[:8]}"
    with _engine_secret():
        ciphertext = encrypt_engine_key(CREDS)
    with _engine_secret(DROPPED):
        server_id = asyncio.run(_online_server(
            admin, model=model, engine_key_enc=ciphertext, single_model_mode=True
        ))
        ok, reason = asyncio.run(warmth.ensure_warm(
            _load(server_id), model, "/v1/chat/completions",
            {"model": model, "messages": [{"role": "user", "content": "x"}], "max_tokens": 1},
        ))
    assert (ok, reason) == (False, "key_unreadable")
    # Nothing was learned about the model, so nothing is cooling down: no engine was touched.
    assert not [key for key in warmth._cooldown if key[0] == server_id]


def test_a_single_model_server_answers_config_not_retry_later():
    """The client-visible half: `model_warming` promises a retry that cannot help (#247)."""
    admin = asyncio.run(_admin_id())
    model = f"warmreq-{uuid.uuid4().hex[:8]}"
    with _engine_secret():
        ciphertext = encrypt_engine_key(CREDS)
    with _engine_secret(DROPPED):
        asyncio.run(_online_server(
            admin, model=model, engine_key_enc=ciphertext, single_model_mode=True
        ))
        raw = asyncio.run(_client_key(admin))
        warmth.reset()
        with TestClient(router_app) as client:
            r = client.post("/v1/chat/completions",
                            headers={"authorization": f"Bearer {raw}"},
                            json={"model": model, "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "server_misconfigured"
    assert "retry-after" not in r.headers  # a config fault is not "busy now, come back"


# --------------------------------------------------------------------------- counts and the drain
def test_the_counts_say_which_key_holds_each_row_and_whether_it_can_still_be_read():
    on_active, legacy, orphan = _seed_fleet(asyncio.run(_admin_id()))
    with _engine_secret():
        rows = {row["key_id"]: row for row in asyncio.run(key_usage())}
        assert rows[stored_key_id(_stored(on_active))]["active"] is True
        assert rows[stored_key_id(_stored(legacy))]["active"] is False
        assert rows[stored_key_id(_stored(legacy))]["accepted"] is True  # the session derivation
        assert rows[stored_key_id(_stored(orphan))]["accepted"] is False
        assert asyncio.run(pending_count()) >= 1  # the legacy row is due to move
        # Still decryptable while the session secret is part of the accepted set (#247's rule).
        assert decrypt_engine_key(_stored(legacy)) == "sk-two"


def test_the_drain_moves_rows_onto_the_active_key_and_keeps_them_readable():
    on_active, legacy, orphan = _seed_fleet(asyncio.run(_admin_id()))
    with _engine_secret():
        summary = asyncio.run(drain_stored_keys())
        assert summary["rewritten"] >= 1
        assert summary["remaining"] == 0
        assert summary["unreadable_rows"] >= 1
        assert decrypt_engine_key(_stored(legacy)) == "sk-two"
        assert stored_key_id(_stored(legacy)) == stored_key_id(_stored(on_active))
        # Idempotent: a second drain has nothing left to do.
        assert asyncio.run(drain_stored_keys())["rewritten"] == 0
        # A key the drain cannot read is left byte-for-byte alone — there is no plaintext to rewrite.
        assert asyncio.run(key_usage())[0]  # the distribution still reports the orphan bucket
        with _engine_secret(DROPPED):
            assert decrypt_engine_key(_stored(orphan)) == "sk-three"
            assert _stored(orphan) != encrypt_engine_key("sk-three")  # not silently re-keyed


def test_the_drain_is_bounded_per_pass_and_finishes_pass_by_pass():
    _seed_fleet(asyncio.run(_admin_id()))
    with _engine_secret():
        pending_before = asyncio.run(pending_count())
        assert pending_before >= 1
        passes = 0
        while True:
            summary = asyncio.run(reencrypt_stored_keys(limit=1))
            passes += 1
            assert summary["rewritten"] == 1  # one row per pass, whatever the fleet holds
            assert summary["remaining"] == pending_before - passes
            if summary["remaining"] == 0:
                break
        assert passes == pending_before


def test_the_migration_pass_reports_what_moved_and_which_key_is_gone(capfd):
    reset_decrypt_failure_log()
    reset_migration_warnings()
    _seed_fleet(asyncio.run(_admin_id()))
    with _engine_secret():
        capfd.readouterr()  # start from this pass's own lines
        summary = asyncio.run(run_migration_pass())
        lines = _log_lines(capfd)
    events = [e["event"] for e in lines]
    moved = [e for e in lines if e["event"] == "engine_keys_reencrypted"]
    assert moved and moved[0]["rows"] == summary["rewritten"]
    missing = [e for e in lines if e["event"] == "engine_keys_unreadable"]
    assert missing and missing[0]["key_ids"] and missing[0]["rows"] >= 1
    assert "decrypt_failed" in events
    for secret in _secrets_in_scope():
        assert secret not in str(lines)  # key-id fingerprints only, never key material
    # The same unreadable key set is not reported again while nothing changes.
    with _engine_secret():
        reset_decrypt_failure_log()  # the row is still unreadable, so it may speak up once more
        capfd.readouterr()
        asyncio.run(run_migration_pass())
        later = _log_lines(capfd)
    assert "decrypt_failed" in [e["event"] for e in later]
    assert "engine_keys_unreadable" not in [e["event"] for e in later]


# --------------------------------------------------------------------------- the admin surfaces
def test_the_admin_api_reports_the_distribution_and_runs_the_drain():
    admin = asyncio.run(_admin_id())
    with _engine_secret():
        with TestClient(router_app) as client:
            _login(client)
            # Seeded inside the running app: the lifespan's own startup pass has already run, so
            # these rows are still pending when the page and the API read them.
            on_active, legacy, orphan = _seed_fleet(admin)
            status = client.get("/admin/api/v1/engine-keys")
            assert status.status_code == 200
            body = status.json()
            assert body["pending"] >= 1
            assert body["unreadable_rows"] >= 1
            assert body["active_key_id"] == stored_key_id(_stored(on_active))
            by_key = {row["key_id"]: row for row in body["keys"]}
            assert by_key[stored_key_id(_stored(legacy))]["accepted"] is True
            assert by_key[stored_key_id(_stored(orphan))]["accepted"] is False
            done = client.post("/admin/api/v1/engine-keys/re-encrypt")
            assert done.status_code == 200
            assert done.json()["remaining"] == 0
            assert stored_key_id(_stored(legacy)) == body["active_key_id"]
            for payload in (status.text, done.text):
                for secret in _secrets_in_scope():
                    assert secret not in payload


def test_the_settings_page_shows_the_counts_and_never_a_secret():
    admin = asyncio.run(_admin_id())
    with _engine_secret():
        with TestClient(router_app) as client:
            _login(client)
            _seed_fleet(admin)
            page = client.get("/settings").text
    assert "Upstream key encryption" in page
    assert "unreadable" in page
    assert "LLM_ROUTER_ENGINE_SECRET_PREVIOUS" in page
    assert "Re-encrypt stored keys now" in page
    for secret in _secrets_in_scope():
        assert secret not in page


def test_the_settings_page_action_reencrypts_and_says_so():
    admin = asyncio.run(_admin_id())
    with _engine_secret():
        with TestClient(router_app) as client:
            _login(client)
            _seed_fleet(admin)
            r = client.post("/settings/engine-keys/re-encrypt",
                            data={"csrf_token": _csrf(client)}, follow_redirects=False)
            assert r.status_code == 303
            page = client.get("/settings").text
    assert "re-encrypted" in page
    assert "could not be read" in page
    assert asyncio.run(pending_count()) == 0


def test_the_named_error_is_a_500_that_promises_nothing_false():
    error = misconfigured_error(["gpu1", "gpu2"])
    assert error.status == 500
    assert error.code == "server_misconfigured"
    assert "gpu1" in error.message and "gpu2" in error.message
    assert error.headers is None  # no Retry-After: retrying a config fault cannot help
    # The single-server form, which is what a sticky relay and the realtime turn answer with.
    single = EngineKeyUnreadable("abcd1234", 7, "gpu1").as_openai_error()
    assert single.status == 500
    assert "gpu1" in single.message
