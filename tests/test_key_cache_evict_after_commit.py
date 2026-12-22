"""#959: the key-cache eviction for an erased account has to land after the commit.

`auth/keys.py` resolves a client key into a principal and caches it for 60 s. Anything that revokes
keys therefore has to evict — and evict *after* the revocation is visible to the next reader. The
delete cascade did neither in the right order: `cascade.deactivate_user` called `evict_user_keys()`
while its caller's transaction was still open, and `delete_account` committed afterwards without
evicting again.

The window is not theoretical and it is not short. The cascade does real awaited work between the
eviction and the commit — an argon2 hash for the tombstone's unusable password (~49 ms, #398), then
tombstoning every server and pool of the account, then deleting grant rows. A `/v1` request that
resolved one of that account's keys during the window read the pre-deletion row, found the key
unrevoked and the account live, and cached the principal for the full TTL. The erasure then committed
and the client kept routing against a deleted account for up to a minute, with nothing in the log to
say why.

`clear_owner_gate_cache()` was already moved out of the cascade for exactly this reason (#395, and
`tests/test_owner_gate_cache.py` says so); the key cache was the half that comment noticed and did
not fix. What is pinned here is the ordering, injected at the place the race lives.

The other three revocation sites were read rather than tested: `set_account_active` (#292's
suspension), `credential_revocation.invalidate_credentials` (#288's password-change cut-off) and both
single-key revoke routes all evict after their `commit()`. The suspension is pinned below so the two
account-level paths cannot drift apart.
"""
from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from fastapi.testclient import TestClient

from buncha_ai.admin import account_lifecycle, cascade
from buncha_ai.auth.keys import authenticate_client_key, cached_client_key, clear_key_cache
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ClientKey
from buncha_ai.security import sha256_hex

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"


@pytest.fixture(autouse=True)
def _cold_key_cache():
    """Start and end with an empty principal cache: a warm entry from another test must never stand
    in for the eviction under test, and this suite must not leave a cached principal behind."""
    clear_key_cache()
    yield
    clear_key_cache()


# --------------------------------------------------------------------------- harness
def _login_admin(client: TestClient) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303, f"sign-in failed for {ADMIN_USER}: {r.status_code}"


def _account_with_key() -> tuple[int, str]:
    """An ordinary account with one live client key, both committed.

    The account arrives through the REST surface. The key row is written directly rather than minted:
    `POST /admin/api/v1/keys` issues a key for *its* caller, and this account is somebody else.
    `key_hash` is the SHA-256 a presented credential is looked up by (#212), so the raw string this
    returns is what a `/v1` request would carry.
    """
    raw = "sk-lr-" + uuid.uuid4().hex
    with TestClient(app) as admin:
        _login_admin(admin)
        created = admin.post(
            "/admin/api/v1/users",
            json={"username": f"kc-{uuid.uuid4().hex[:10]}", "password": USER_PASS, "is_admin": False},
        )
        assert created.status_code == 201, created.text
        user_id = created.json()["id"]

    async def _seed() -> None:
        async with get_session_factory()() as session:
            session.add(ClientKey(user_id=user_id, name="inference",
                                  key_hash=sha256_hex(raw), key_prefix="sk-lr-"))
            await session.commit()

    asyncio.run(_seed())
    return user_id, raw


def _resolve(raw: str):
    """One `/v1`-style key lookup, on its own session, returning whatever the cache now holds."""
    async def _go():
        async with get_session_factory()() as session:
            await authenticate_client_key(raw, session)
        return cached_client_key(raw)

    return asyncio.run(_go())


# --------------------------------------------------------------------------- the race
def test_a_key_resolved_during_the_cascade_is_evicted_after_the_commit(monkeypatch):
    """#959 itself: the eviction was early and never repeated, so the re-cached principal survived.

    The racing lookup is injected *inside* the erasure, after the cascade has run and before the
    commit — which is the interleaving the finding names, and the only one a single-process test can
    force on purpose. Driving it through `DELETE /users/{id}` keeps the honest commit site in place:
    there is no other path that commits this cascade.
    """
    user_id, raw = _account_with_key()
    assert _resolve(raw) is not None, "the key must be cached before the erasure for this to mean anything"

    real_cascade = account_lifecycle.deactivate_user

    async def _cascading_erasure(session, erased_id: int) -> None:
        await real_cascade(session, erased_id)
        # Still uncommitted: a concurrent request reads the pre-deletion row and warms the cache.
        async with get_session_factory()() as other:
            assert await authenticate_client_key(raw, other) is not None
        assert cached_client_key(raw) is not None

    monkeypatch.setattr(account_lifecycle, "deactivate_user", _cascading_erasure)

    with TestClient(app) as admin:
        _login_admin(admin)
        assert admin.delete(f"/admin/api/v1/users/{user_id}").status_code == 204

    assert cached_client_key(raw) is None, (
        "the erasure committed while the principal it had evicted was cached again from the "
        "pre-deletion row, so that key kept routing for the rest of the 60 s TTL"
    )
    assert _resolve(raw) is None, "the committed tombstone must refuse the key on a fresh lookup too"


def test_the_cascade_does_not_evict_while_its_transaction_is_open():
    """The other half of the fix: the eviction is the caller's, because the cascade never commits.

    Evicting inside the cascade is what opened the window — a cache miss during it is answered from
    storage that still says the account is live. Keeping the store untouched there, and evicting once
    after the commit, is the rule #395 already wrote for the parked-owner flush beside it.
    """
    user_id, raw = _account_with_key()
    assert _resolve(raw) is not None

    async def _unclosed_cascade():
        async with get_session_factory()() as session:
            await cascade.deactivate_user(session, user_id)
            return cached_client_key(raw)

    assert asyncio.run(_unclosed_cascade()) is not None, (
        "the cascade flushed a cache for a tombstone nobody can see yet; the caller's commit is "
        "the point at which the eviction becomes true"
    )


def test_the_suspension_evicts_after_its_commit_too():
    """Drift guard: #292's suspension already evicts post-commit, and the two paths must stay alike.

    A key cached before the switch is gone once the route returns. Nothing here forces a racing
    lookup — `set_account_active` commits before it evicts, so the window this test would inject into
    does not exist on that path.
    """
    user_id, raw = _account_with_key()
    assert _resolve(raw) is not None
    with TestClient(app) as admin:
        _login_admin(admin)
        r = admin.patch(f"/admin/api/v1/users/{user_id}", json={"is_active": False})
        assert r.status_code == 200, r.text
    assert cached_client_key(raw) is None, "a suspension left its account's principal cached"
    assert _resolve(raw) is None


def test_the_order_is_written_down_where_an_operator_reads_the_cascade():
    """`docs/security.md` said the cascade drops the cache entries; that sentence is the bug."""
    from pathlib import Path

    security = (Path(__file__).resolve().parents[1] / "docs" / "security.md").read_text(encoding="utf-8")
    assert "#959" in security
    assert "evict_user_keys" in security
