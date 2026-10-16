"""Phase 10 hardening tests (§16.10, §11): SSRF guard, log redaction, the OpenAI error
envelope across /v1, the optional per-key rate cap, and drain-aware readiness.
"""
from __future__ import annotations

import asyncio
import os
import tempfile

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select
from structlog.testing import capture_logs

from llm_router import main, models
from llm_router import db as db_module
from llm_router.auth.keys import clear_key_cache
from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.bootstrap import bootstrap_admin
from llm_router.config import get_settings
from llm_router.db import get_engine, get_session_factory
from llm_router.logging_config import REDACTED, redact_headers
from llm_router.main import app
from llm_router.models import ClientKey, KeyPriority, User
from llm_router.proxy import ratelimit
from llm_router.proxy.errors import OpenAIAPIError
from llm_router.proxy.ssrf import validate_engine_url
from llm_router.security import hash_password, sha256_hex

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]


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


def _admin_id() -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None and admin.id is not None
            return admin.id

    return asyncio.run(_go())


def _create_key(user_id: int) -> str:
    raw = generate_client_key()

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            session.add(ClientKey(
                user_id=user_id, name="sec-test", key_hash=hash_token(raw),
                key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=False,
            ))
            await session.commit()

    asyncio.run(_go())
    return raw


def _assert_envelope(resp, status: int, code: str | None = None) -> None:
    """Every router-generated /v1 error must be OpenAI-shaped (§7)."""
    assert resp.status_code == status, resp.text
    body = resp.json()
    assert "error" in body, body
    err = body["error"]
    for key in ("message", "type", "param", "code"):
        assert key in err, err
    assert isinstance(err["message"], str) and err["message"]
    if code is not None:
        assert err["code"] == code, err


# --------------------------------------------------------------------------- log redaction (§11)
def test_redact_headers_masks_sensitive_headers():
    out = redact_headers({
        "Authorization": "Bearer sk-lr-supersecret",
        "x-api-key": "another-secret",
        "Cookie": "lr_session=signed; lr_csrf=token",
        "X-Tunnel-Token": "tun-supersecret",
        "Proxy-Authorization": "Bearer zzz",
        "Content-Type": "application/json",
        "X-Request-Id": "keep-me",
    })
    for sensitive in ("Authorization", "x-api-key", "Cookie", "X-Tunnel-Token", "Proxy-Authorization"):
        assert out[sensitive] == REDACTED
    # Non-sensitive headers are preserved verbatim.
    assert out["Content-Type"] == "application/json"
    assert out["X-Request-Id"] == "keep-me"


def test_client_keys_are_stored_hashed_not_plaintext():
    _ensure_admin()
    admin_id = _admin_id()
    raw = _create_key(admin_id)

    async def _go():
        factory = get_session_factory()
        async with factory() as session:
            return (await session.exec(select(ClientKey).where(ClientKey.key_prefix == "sk-lr-test"))).all()

    rows = asyncio.run(_go())
    matches = [r for r in rows if r.key_hash == sha256_hex(raw)]
    assert matches, "the key must be retrievable by its SHA-256 hash"
    row = matches[0]
    assert row.key_hash == sha256_hex(raw)
    # The plaintext secret appears nowhere on the stored row.
    assert raw not in str(row.model_dump())
    assert raw.startswith("sk-lr-")


def test_bootstrap_generated_password_is_not_in_structured_logs(capsys):
    """The ephemeral first-boot password is printed to the console but never logged (§11)."""
    prev_data_dir = os.environ.get("LLM_ROUTER_DATA_DIR")
    # Force the generated-password path: conftest seeds bootstrap creds into the env, so
    # drop them (and any config.yaml) for this isolated run against a fresh empty DB.
    prev_user = os.environ.pop("LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME", None)
    prev_pass = os.environ.pop("LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD", None)
    tmp = tempfile.mkdtemp(prefix="lr_boot_", dir="/tmp/opencode")
    os.environ["LLM_ROUTER_DATA_DIR"] = tmp
    get_settings.cache_clear()
    asyncio.run(db_module.dispose_engine())
    try:
        # Fresh, empty schema so bootstrap takes the generated-password path.
        async def _mk() -> None:
            engine = get_engine()
            async with engine.begin() as conn:
                await conn.run_sync(models.SQLModel.metadata.create_all)

        asyncio.run(_mk())

        with capture_logs() as events:
            asyncio.run(bootstrap_admin())

        generated = [e for e in events if e.get("event") == "bootstrap_admin_generated"]
        assert generated, "expected the generated-password path to run"
        # No structured log event carries the secret under any key.
        assert all("password" not in e for e in events), events
        # It is surfaced once on the console instead.
        assert "ephemeral admin password" in capsys.readouterr().out
    finally:
        asyncio.run(db_module.dispose_engine())
        os.environ["LLM_ROUTER_DATA_DIR"] = prev_data_dir
        if prev_user is not None:
            os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"] = prev_user
        if prev_pass is not None:
            os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"] = prev_pass
        get_settings.cache_clear()
        _ensure_admin()  # restore the shared admin/schema for later tests


# --------------------------------------------------------------------------- SSRF guard (§11)
def test_ssrf_blocks_metadata_even_when_private_allowed():
    # 169.254.169.254 (cloud metadata) is always blocked, regardless of policy.
    with pytest.raises(ValueError):
        validate_engine_url("http://169.254.169.254/latest/meta-data/", allow_private=True)


def test_ssrf_blocks_private_and_loopback_when_hardened():
    with pytest.raises(ValueError):
        validate_engine_url("http://127.0.0.1:8000", allow_private=False)
    with pytest.raises(ValueError):
        validate_engine_url("http://10.1.2.3:8000", allow_private=False)
    with pytest.raises(ValueError):
        validate_engine_url("http://192.168.1.5:8000", allow_private=False)


def test_ssrf_allows_private_by_default_for_self_hosted_engines():
    # Default posture: dialing your own loopback / LAN engines is permitted.
    validate_engine_url("http://127.0.0.1:8000", allow_private=True)
    validate_engine_url("http://localhost:8000", allow_private=True)


def test_ssrf_rejects_bad_scheme_and_unresolvable_host():
    with pytest.raises(ValueError):
        validate_engine_url("ftp://127.0.0.1:21", allow_private=True)
    with pytest.raises(ValueError):
        validate_engine_url("not-a-url", allow_private=True)
    with pytest.raises(ValueError):
        validate_engine_url("http://this-host-does-not-exist.invalid:8000", allow_private=True)


def test_ssrf_guard_rejects_metadata_url_via_api():
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        r = c.post(
            "/admin/api/v1/servers",
            json={"name": "pivot", "connect_mode": "direct", "engine_url": "http://169.254.169.254/"},
        )
        assert r.status_code == 422
        assert "blocked" in r.json()["detail"].lower()


def test_ssrf_guard_rejects_private_when_hardened_via_api():
    _ensure_admin()
    settings = get_settings()
    prev = settings.allow_private_engine_urls
    settings.allow_private_engine_urls = False
    try:
        with TestClient(app) as c:
            _login(c)
            r = c.post(
                "/admin/api/v1/servers",
                json={"name": "lan", "connect_mode": "direct", "engine_url": "http://127.0.0.1:9/"},
            )
            assert r.status_code == 422
            assert "private" in r.json()["detail"].lower()
    finally:
        settings.allow_private_engine_urls = prev


# --------------------------------------------------------------------------- error envelope (§7)
def test_v1_router_errors_use_the_openai_envelope():
    _ensure_admin()
    clear_key_cache()
    admin_id = _admin_id()
    key = _create_key(admin_id)
    with TestClient(app) as c:
        # 401 — no API key.
        _assert_envelope(c.get("/v1/models"), 401, code="missing_key")

        # 400 — valid key but the body has no 'model'.
        _assert_envelope(
            c.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json={"messages": [{"role": "user", "content": "hi"}]},
            ),
            400,
        )

        # 404 — valid key, model hosted by no server.
        _assert_envelope(
            c.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json={"model": "no-such-model-xyz", "messages": [{"role": "user", "content": "hi"}]},
            ),
            404,
            code="model_not_found",
        )


# --------------------------------------------------------------------------- rate cap (§11)
def test_rate_limiter_token_bucket_unit():
    ratelimit.reset_rate_limiter()
    settings = get_settings()
    prev = settings.rate_limit_per_key_per_min
    settings.rate_limit_per_key_per_min = 3
    try:
        for _ in range(3):
            ratelimit.check_key_rate(987654)  # within capacity — no raise
        with pytest.raises(OpenAIAPIError) as exc:
            ratelimit.check_key_rate(987654)
        assert exc.value.status == 429
        assert exc.value.code == "rate_limit_exceeded"
    finally:
        settings.rate_limit_per_key_per_min = prev
        ratelimit.reset_rate_limiter()


def test_rate_limit_returns_429_envelope_on_v1():
    _ensure_admin()
    clear_key_cache()
    ratelimit.reset_rate_limiter()
    admin_id = _admin_id()
    key = _create_key(admin_id)
    settings = get_settings()
    prev = settings.rate_limit_per_key_per_min
    settings.rate_limit_per_key_per_min = 1
    try:
        with TestClient(app) as c:
            headers = {"Authorization": f"Bearer {key}"}
            first = c.get("/v1/models", headers=headers)
            assert first.status_code == 200
            second = c.get("/v1/models", headers=headers)
            _assert_envelope(second, 429, code="rate_limit_exceeded")
            assert "retry-after" in second.headers
    finally:
        settings.rate_limit_per_key_per_min = prev
        ratelimit.reset_rate_limiter()
        clear_key_cache()


# --------------------------------------------------------------------------- readiness / drain (§13)
def test_readyz_reports_draining_while_healthz_stays_ok():
    with TestClient(app) as c:
        assert c.get("/readyz").status_code == 200
        main._state["ready"] = False
        try:
            draining = c.get("/readyz")
            assert draining.status_code == 503
            assert draining.json()["status"] == "draining"
            # Liveness stays healthy during drain so the orchestrator keeps the container.
            assert c.get("/healthz").status_code == 200
        finally:
            main._state["ready"] = True


# --------------------------------------------------------------------------- password hashing via pwdlib (#41)
def test_password_hash_roundtrip_and_rehash_policy():
    from llm_router.security import hash_password, needs_rehash, verify_password

    h = hash_password("correct horse battery")
    assert h.startswith("$argon2id$")  # argon2id, unchanged format
    assert verify_password(h, "correct horse battery") is True
    assert verify_password(h, "wrong password") is False
    assert needs_rehash(h) is False  # produced with the current parameters

    # A hash made with weaker parameters is flagged for rehash under the current policy.
    from pwdlib.hashers.argon2 import Argon2Hasher

    weak = Argon2Hasher(time_cost=1, memory_cost=1024, parallelism=1).hash("x")
    assert needs_rehash(weak) is True

    # A malformed stored hash never authenticates and is flagged for refresh (no crash).
    assert verify_password("not-a-real-hash", "x") is False
    assert needs_rehash("not-a-real-hash") is True


def test_existing_argon2_cffi_hashes_stay_valid_after_the_swap():
    """pwdlib[argon2] wraps argon2-cffi with identical parameters, so hashes written before the
    swap verify unchanged and need no rehash — no data migration is required."""
    from argon2 import PasswordHasher

    from llm_router.security import needs_rehash, verify_password

    legacy = PasswordHasher(
        time_cost=3, memory_cost=65_536, parallelism=4, hash_len=32
    ).hash("pre-swap-password")
    assert verify_password(legacy, "pre-swap-password") is True
    assert verify_password(legacy, "nope") is False
    assert needs_rehash(legacy) is False
